"""Focused integration and dashboard evidence for the Rumble data repository."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from aggregate import aggregate, aggregate_game_type
from check_snapshots import changed_manifest_entries
from common import normalized_catalog_bots
from compact import compact
from ingest import ingest
from publication import publish_current, rollover
from sync_catalog import RETRY_DELAYS_SECONDS, fetch_source, sync, synchronized_catalog
from validate import RepositoryError, ValidationError, engine_pin


class RumbleDataTests(unittest.TestCase):
    """Exercise repository contracts through the public script functions."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "clients").mkdir()
        self.write("engine.json", {"schemaVersion": 1, "behaviorVersion": 1, "gameTypes": {"1v1": {"rounds": 35, "battlefield": [800, 600], "participants": 2}}})
        self.write("bans.json", {"schemaVersion": 1, "bannedAccounts": [], "disqualifiedBots": []})
        self.write("exclusions.json", {"schemaVersion": 1, "battleIds": []})
        self.write("clients/alice.json", {"schemaVersion": 1, "account": "alice", "clientIds": ["alice-desktop"]})
        self.write("catalog.json", {"schemaVersion": 1, "bots": [
            {"name": "Alpha", "version": "1.0", "platform": "Python", "owner": "alpha-owner", "status": "active"},
            {"name": "Bravo", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active"},
            {"name": "Charlie", "version": "1.0", "platform": "Python", "owner": "charlie-owner", "status": "active"},
        ]})

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, relative: str, value: object) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def envelope(self, *, battle_id: str = "d290f1ee-6c54-4b01-90e6-d701748f0851", behavior_version: int = 1) -> dict:
        return {"schemaVersion": 1, "clientId": "alice-desktop", "clientVersion": "0.1.0", "results": [{
            "battleId": battle_id, "completedAt": "2026-08-02T12:00:00Z", "client": {"id": "alice-desktop", "version": "0.1.0"}, "engine": {"behaviorVersion": behavior_version},
            "gameType": "1v1", "rounds": 35, "arenaWidth": 800, "arenaHeight": 600,
            "participants": [self.participant("Alpha", rank=1, total_score=80, first_places=35), self.participant("Bravo", rank=2, total_score=20, second_places=35)],
        }]}

    @staticmethod
    def participant(name: str, *, rank: int, total_score: int, first_places: int = 0, second_places: int = 0, third_places: int = 0) -> dict:
        return {"name": name, "version": "1.0", "isTeam": False, "rank": rank, "totalScore": total_score, "survival": 0, "lastSurvivorBonus": 0, "bulletDamage": 0, "bulletKillBonus": 0, "ramDamage": 0, "ramKillBonus": 0, "firstPlaces": first_places, "secondPlaces": second_places, "thirdPlaces": third_places}

    def testRDA001_IntegrationPositive_valid_batch_becomes_immutable_fact_and_projections(self) -> None:
        outcomes = ingest(self.root, self.envelope(), account="alice")
        self.assertTrue(outcomes[0].accepted)
        self.assertTrue((self.root / "results/raw/2026/08" / f"{outcomes[0].accepted.digest}.json").is_file())
        aggregate(self.root)
        leaderboard = json.loads((self.root / "leaderboard/1v1.json").read_text(encoding="utf-8"))
        self.assertEqual("Alpha", leaderboard["entries"][0]["name"])
        needed = json.loads((self.root / "matchmaking/matches_needed-1v1.json").read_text(encoding="utf-8"))
        self.assertIn(["Alpha 1.0", "Charlie 1.0"], [pair["bots"] for pair in needed["priorityPairs"]])

    def testRDA001_IntegrationPositive_issue_inbox_uses_GitHub_submitter_account(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "ingest.yml").read_text(encoding="utf-8")

        self.assertIn("{number,user,body}", workflow)
        self.assertIn("account=$(jq -r .user.login .inbox/issue.json)", workflow)
        self.assertNotIn(".author.login", workflow)

    def testUnitPositive_engine_pin_accepts_optional_immutable_client_image(self) -> None:
        configured = json.loads((self.root / "engine.json").read_text(encoding="utf-8"))
        configured["clientImage"] = "ghcr.io/robocode-dev/rumble-client@sha256:" + "a" * 64
        self.write("engine.json", configured)

        self.assertEqual(configured["clientImage"], engine_pin(self.root)["clientImage"])

    def testUnitNegative_engine_pin_rejects_mutable_client_image_tag(self) -> None:
        configured = json.loads((self.root / "engine.json").read_text(encoding="utf-8"))
        configured["clientImage"] = "ghcr.io/robocode-dev/rumble-client:latest"
        self.write("engine.json", configured)

        with self.assertRaisesRegex(ValidationError, "immutable GHCR"):
            engine_pin(self.root)

    def testRDA001_IntegrationPositive_valid_records_survive_invalid_batch_neighbors(self) -> None:
        envelope = self.envelope()
        invalid = self.envelope(battle_id="a290f1ee-6c54-4b01-90e6-d701748f0851")["results"][0]
        invalid["participants"][0].pop("rank")
        envelope["results"].append(invalid)
        outcomes = ingest(self.root, envelope, account="alice")
        self.assertTrue(outcomes[0].accepted)
        self.assertIsNone(outcomes[1].accepted)
        self.assertIn("rank", outcomes[1].error)
        self.assertEqual(1, len(list((self.root / "results/raw").rglob("*.json"))))

    def testRDA002_IntegrationNegative_structural_records_never_persist(self) -> None:
        malformed = self.envelope()["results"][0]
        malformed.pop("rounds")
        outcome = ingest(self.root, {**self.envelope(), "results": [malformed]}, account="alice")[0]
        self.assertIsNone(outcome.accepted)
        self.assertIn("rounds", outcome.error)
        self.assertFalse((self.root / "results/raw").exists())

    def testRDA001_IntegrationPositive_identical_retry_is_idempotently_accepted(self) -> None:
        self.assertTrue(ingest(self.root, self.envelope(), account="alice")[0].accepted)
        retry = ingest(self.root, self.envelope(), account="alice")[0]
        self.assertTrue(retry.accepted)
        self.assertEqual(1, len(list((self.root / "results/raw").rglob("*.json"))))

    def testRDA001_IntegrationPositive_identical_retry_survives_current_pin_change(self) -> None:
        self.assertTrue(ingest(self.root, self.envelope(), account="alice")[0].accepted)
        self.write("engine.json", {"schemaVersion": 1, "behaviorVersion": 2, "gameTypes": {"1v1": {"rounds": 35, "battlefield": [800, 600], "participants": 2}}})
        retry = ingest(self.root, self.envelope(), account="alice")[0]
        self.assertTrue(retry.accepted)
        self.assertEqual(1, len(list((self.root / "results/raw").rglob("*.json"))))

    def testRDA002_IntegrationNegative_conflicting_battle_id_is_rejected(self) -> None:
        self.assertTrue(ingest(self.root, self.envelope(), account="alice")[0].accepted)
        conflicting = self.envelope()
        conflicting["results"][0]["completedAt"] = "2026-08-02T12:01:00Z"
        duplicate = ingest(self.root, conflicting, account="alice")[0]
        self.assertIsNone(duplicate.accepted)
        self.assertIn("duplicate battleId", duplicate.error)
        self.assertEqual(1, len(list((self.root / "results/raw").rglob("*.json"))))

    def testRDA002_IntegrationNegative_duplicate_within_one_batch_is_rejected(self) -> None:
        envelope = self.envelope()
        envelope["results"].append(dict(envelope["results"][0]))
        outcomes = ingest(self.root, envelope, account="alice")
        self.assertTrue(outcomes[0].accepted)
        self.assertIsNone(outcomes[1].accepted)
        self.assertIn("duplicate battleId", outcomes[1].error)
        self.assertEqual(1, len(list((self.root / "results/raw").rglob("*.json"))))

    def testArch_successful_receipts_follow_fact_publication(self) -> None:
        workflow = (ROOT / ".github/workflows/ingest.yml").read_text(encoding="utf-8")
        self.assertLess(workflow.index("git push"), workflow.index("gh issue comment"))

    def run_ingest(self, envelope: object) -> subprocess.CompletedProcess:
        """Run the ingest command as the workflow does and return its exit code and output."""
        self.write("inbox/envelope.json", envelope)
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "ingest.py"), "--root", str(self.root), "--account", "alice", "--input", str(self.root / "inbox/envelope.json")],
            capture_output=True, text=True, check=False,
        )

    def testRDA001_IntegrationNegative_a_repository_fault_holds_the_batch_and_never_refuses_it(self) -> None:
        # A refusal stops the contributor's program from sending, so a fault in the repository's own inputs must not give one.
        self.write("catalog.json", {"schemaVersion": 1, "bots": [
            {"name": "Alpha", "version": "1.0", "status": "active"}, {"name": "Alpha", "version": "1.0", "status": "active"},
        ]})
        with self.assertRaises(RepositoryError):
            ingest(self.root, self.envelope(), account="alice")
        held = self.run_ingest(self.envelope())
        self.assertEqual(2, held.returncode, held.stdout)
        self.assertIn("repository fault", held.stdout)

        # The same for a missing moderation file, which is read for each record.
        self.tearDown()
        self.setUp()
        (self.root / "bans.json").unlink()
        self.assertEqual(2, self.run_ingest(self.envelope()).returncode)
        self.assertFalse((self.root / "results/raw").exists(), "nothing is kept from a held batch")

        # An envelope-level fault of the contributor's own is still a refusal.
        self.tearDown()
        self.setUp()
        refused = self.run_ingest({**self.envelope(), "clientId": "someone-else"})
        self.assertEqual(1, refused.returncode, refused.stdout)

    def testArch_ingest_workflow_holds_an_issue_open_on_a_repository_fault(self) -> None:
        workflow = (ROOT / ".github/workflows/ingest.yml").read_text(encoding="utf-8")
        loop = workflow[workflow.index("status=0"):workflow.index("done < .inbox/issues")]
        held = loop[loop.index('elif [ "$status" -eq 1 ]'):]
        self.assertIn("held-issues", held)
        self.assertLess(held.index("held-issues"), held.index("continue"), "a held issue gets no comment and is not closed")
        self.assertIn("exit 1", workflow[workflow.index("Publish durable receipts"):], "a held issue fails the run visibly")

    def testArch_ingest_workflow_labels_a_result_issue_the_contributor_could_not_label(self) -> None:
        # The programs open the issue as the contributor, who cannot set a label; without this step no result is read.
        workflow = (ROOT / ".github/workflows/ingest.yml").read_text(encoding="utf-8")
        self.assertIn("types: [opened, labeled]", workflow)
        self.assertIn("startsWith(github.event.issue.title, '[result]')", workflow)
        self.assertIn("--add-label result-submission", workflow)
        self.assertLess(workflow.index("--add-label result-submission"), workflow.index("Stage labelled issue inbox"))

    def testRDA002_IntegrationNegative_a_completion_time_in_another_form_rejects_only_its_record(self) -> None:
        envelope = self.envelope()
        odd = self.envelope(battle_id="a290f1ee-6c54-4b01-90e6-d701748f0851")["results"][0]
        odd["completedAt"] = "20260802T120000Z"
        envelope["results"].append(odd)
        outcomes = ingest(self.root, envelope, account="alice")
        self.assertTrue(outcomes[0].accepted)
        self.assertIsNone(outcomes[1].accepted)
        self.assertIn("YYYY-MM-DD", outcomes[1].error)

    def testRDA002_IntegrationNegative_rejects_each_documented_structural_violation(self) -> None:
        invalid_records = []
        cases = (
            ("a290f1ee-6c54-4b01-90e6-d701748f0851", lambda record: record.update({"client": {"id": "alice-desktop", "version": "other"}}), "record client identity"),
            ("b290f1ee-6c54-4b01-90e6-d701748f0851", lambda record: record["engine"].update({"behaviorVersion": True}), "engine.behaviorVersion"),
            ("c290f1ee-6c54-4b01-90e6-d701748f0851", lambda record: record.update({"arenaWidth": 801}), "arena dimensions"),
            ("d290f1ee-6c54-4b01-90e6-d701748f0852", lambda record: record["participants"][0].update({"isTeam": True}), "isTeam"),
            ("e290f1ee-6c54-4b01-90e6-d701748f0851", lambda record: record["participants"][0].update({"totalScore": 1.5}), "totalScore"),
            ("f290f1ee-6c54-4b01-90e6-d701748f0851", lambda record: record["participants"][1].update({"rank": 3}), "1224"),
            ("0290f1ee-6c54-4b01-90e6-d701748f0851", lambda record: record["participants"][0].update({"firstPlaces": 36}), "firstPlaces"),
            ("1290f1ee-6c54-4b01-90e6-d701748f0851", lambda record: (record["participants"][0].update({"secondPlaces": 1}), record["participants"][1].update({"secondPlaces": 34})), "participant place counts"),
        )
        for battle_id, mutate, expected_error in cases:
            record = self.envelope(battle_id=battle_id)["results"][0]
            mutate(record)
            invalid_records.append((record, expected_error))
        envelope = self.envelope()
        envelope["results"] = [record for record, _ in invalid_records]
        outcomes = ingest(self.root, envelope, account="alice")
        for outcome, (_, expected_error) in zip(outcomes, invalid_records):
            self.assertIsNone(outcome.accepted)
            self.assertIn(expected_error, outcome.error)
        self.assertFalse((self.root / "results/raw").exists())

    def testRDA001_IntegrationPositive_twinduel_requires_team_result_entries(self) -> None:
        self.write("engine.json", {"schemaVersion": 1, "behaviorVersion": 1, "gameTypes": {"twinduel": {"rounds": 75, "battlefield": [800, 800], "participants": 4}}})
        self.write("catalog.json", {"schemaVersion": 1, "bots": [
            {"name": "Alpha", "version": "1.0", "platform": "Python", "owner": "alpha-owner", "status": "active", "teamMembers": []},
            {"name": "Bravo", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active", "teamMembers": []},
            {"name": "Charlie", "version": "1.0", "platform": "Python", "owner": "charlie-owner", "status": "active", "teamMembers": []},
            {"name": "Delta", "version": "1.0", "platform": "Python", "owner": "delta-owner", "status": "active", "teamMembers": []},
            {"name": "Alpha Team", "version": "1.0", "platform": "Python", "owner": "alpha-owner", "status": "active", "teamMembers": ["Alpha 1.0", "Bravo 1.0"]},
            {"name": "Bravo Team", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active", "teamMembers": ["Charlie 1.0", "Delta 1.0"]},
        ]})
        record = self.envelope()["results"][0]
        record.update({"gameType": "twinduel", "rounds": 75, "arenaWidth": 800, "arenaHeight": 800, "participants": [
            {**self.participant("Alpha Team", rank=1, total_score=80, first_places=150), "isTeam": True},
            {**self.participant("Bravo Team", rank=2, total_score=20, second_places=150), "isTeam": True},
        ]})
        self.assertTrue(ingest(self.root, {**self.envelope(), "results": [record]}, account="alice")[0].accepted)

    def testRDA001_IntegrationPositive_every_ranked_type_advises_under_sampled_pairs(self) -> None:
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["bots"]
        catalog.extend([
            {"name": "Delta", "version": "1.0", "platform": "Python", "owner": "delta-owner", "status": "active", "teamMembers": []},
            {"name": "Alpha Team", "version": "1.0", "platform": "Python", "owner": "alpha-owner", "status": "active", "teamMembers": ["Alpha 1.0", "Bravo 1.0"]},
            {"name": "Bravo Team", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active", "teamMembers": ["Charlie 1.0", "Delta 1.0"]},
        ])
        record = self.envelope()["results"][0]
        for game_type in ("1v1", "twinduel", "melee"):
            expected_pair = ["Alpha Team 1.0", "Bravo Team 1.0"] if game_type == "twinduel" else ["Alpha 1.0", "Bravo 1.0"]
            game_record = record | {"gameType": game_type}
            if game_type == "twinduel":
                game_record = game_record | {"participants": [
                    {**record["participants"][0], "name": "Alpha Team", "isTeam": True},
                    {**record["participants"][1], "name": "Bravo Team", "isTeam": True},
                ]}
            _, _, needed = aggregate_game_type([game_record], catalog, game_type, behavior_version=1)
            alpha_bravo = next(pair for pair in needed["priorityPairs"] if pair["bots"] == expected_pair)
            self.assertEqual(1, alpha_bravo["have"])
            self.assertEqual("under-sampled", alpha_bravo["reason"])

    def testRDA001_IntegrationPositive_catalog_sync_admits_published_bot_results(self) -> None:
        source = {
            "schemaVersion": 1,
            "generatedAt": "2026-08-03T12:00:00Z",
            "commit": "source-commit",
            "bots": [
                {"name": "Orbit", "version": "1.0.2", "platform": "Python", "owner": "orbit-owner", "status": "active"},
                {"name": "Bravo", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active"},
            ],
        }
        self.write("catalog.json", {"schemaVersion": 1, "source": "https://example.test/bots/index.json", "bots": []})
        synchronized = synchronized_catalog(json.loads((self.root / "catalog.json").read_text(encoding="utf-8")), lambda _: json.dumps(source).encode("utf-8"))
        self.write("catalog.json", synchronized)
        record = self.envelope()["results"][0]
        record["participants"][0].update({"name": "Orbit", "version": "1.0.2"})
        outcome = ingest(self.root, {**self.envelope(), "results": [record]}, account="alice")[0]
        self.assertTrue(outcome.accepted)

    def testRDA005_IntegrationPositive_catalog_membership_controls_result_validation_and_matchmaking(self) -> None:
        self.write("engine.json", {"schemaVersion": 1, "behaviorVersion": 1, "gameTypes": {
            "1v1": {"rounds": 35, "battlefield": [800, 600], "participants": 2},
            "melee": {"rounds": 35, "battlefield": [800, 600], "participants": 2},
            "twinduel": {"rounds": 75, "battlefield": [800, 800], "participants": 4},
        }})
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["bots"]
        catalog.extend([
            {"name": "Delta", "version": "1.0", "platform": "Python", "owner": "delta-owner", "status": "active"},
            {"name": "Alpha Team", "version": "1.0", "platform": "Python", "owner": "alpha-owner", "status": "active", "teamMembers": ["Alpha 1.0", "Bravo 1.0"]},
            {"name": "Bravo Team", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active", "teamMembers": ["Charlie 1.0", "Delta 1.0"]},
        ])
        self.write("catalog.json", {"schemaVersion": 1, "bots": catalog})

        individual = self.envelope()["results"][0]
        melee = self.envelope(battle_id="a290f1ee-6c54-4b01-90e6-d701748f0851")["results"][0] | {"gameType": "melee"}
        twinduel = self.envelope(battle_id="b290f1ee-6c54-4b01-90e6-d701748f0851")["results"][0] | {
            "gameType": "twinduel", "rounds": 75, "arenaWidth": 800, "arenaHeight": 800,
            "participants": [
                {**self.participant("Alpha Team", rank=1, total_score=80, first_places=150), "isTeam": True},
                {**self.participant("Bravo Team", rank=2, total_score=20, second_places=150), "isTeam": True},
            ],
        }
        outcomes = ingest(self.root, {**self.envelope(), "results": [individual, melee, twinduel]}, account="alice")

        self.assertTrue(all(outcome.accepted for outcome in outcomes))
        _, _, individual_needed = aggregate_game_type([], catalog, "1v1", behavior_version=1)
        _, _, melee_needed = aggregate_game_type([], catalog, "melee", behavior_version=1)
        _, _, team_needed = aggregate_game_type([], catalog, "twinduel", behavior_version=1)
        self.assertEqual({"Alpha 1.0", "Bravo 1.0", "Charlie 1.0", "Delta 1.0"}, {bot for pair in individual_needed["priorityPairs"] for bot in pair["bots"]})
        self.assertEqual({"Alpha 1.0", "Bravo 1.0", "Charlie 1.0", "Delta 1.0"}, {bot for pair in melee_needed["priorityPairs"] for bot in pair["bots"]})
        self.assertEqual([["Alpha Team 1.0", "Bravo Team 1.0"]], [pair["bots"] for pair in team_needed["priorityPairs"]])

    def testRDA005_IntegrationNegative_rejects_ineligible_or_overlapping_team_entries(self) -> None:
        self.write("engine.json", {"schemaVersion": 1, "behaviorVersion": 1, "gameTypes": {
            "1v1": {"rounds": 35, "battlefield": [800, 600], "participants": 2},
            "twinduel": {"rounds": 75, "battlefield": [800, 800], "participants": 4},
        }})
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["bots"]
        catalog.extend([
            {"name": "Alpha Team", "version": "1.0", "platform": "Python", "owner": "alpha-owner", "status": "active", "teamMembers": ["Alpha 1.0", "Bravo 1.0"]},
            {"name": "Bravo Team", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active", "teamMembers": ["Bravo 1.0", "Charlie 1.0"]},
        ])
        self.write("catalog.json", {"schemaVersion": 1, "bots": catalog})
        team_in_individual = self.envelope()["results"][0]
        team_in_individual["participants"][0].update({"name": "Alpha Team", "isTeam": False})
        individual_in_team = self.envelope(battle_id="c290f1ee-6c54-4b01-90e6-d701748f0851")["results"][0] | {
            "gameType": "twinduel", "rounds": 75, "arenaWidth": 800, "arenaHeight": 800,
            "participants": [
                {**self.participant("Alpha", rank=1, total_score=80, first_places=150), "isTeam": True},
                {**self.participant("Bravo", rank=2, total_score=20, second_places=150), "isTeam": True},
            ],
        }
        overlapping_teams = self.envelope(battle_id="d290f1ee-6c54-4b01-90e6-d701748f0851")["results"][0] | {
            "gameType": "twinduel", "rounds": 75, "arenaWidth": 800, "arenaHeight": 800,
            "participants": [
                {**self.participant("Alpha Team", rank=1, total_score=80, first_places=150), "isTeam": True},
                {**self.participant("Bravo Team", rank=2, total_score=20, second_places=150), "isTeam": True},
            ],
        }

        outcomes = ingest(self.root, {**self.envelope(), "results": [team_in_individual, individual_in_team, overlapping_teams]}, account="alice")

        self.assertEqual([False, False, False], [outcome.accepted is not None for outcome in outcomes])
        self.assertIn("not eligible", outcomes[0].error)
        self.assertIn("not eligible", outcomes[1].error)
        self.assertIn("must not share", outcomes[2].error)

        catalog[-1]["teamMembers"] = ["Bravo 1.0", "Missing 1.0"]
        self.write("catalog.json", {"schemaVersion": 1, "bots": catalog})
        with self.assertRaisesRegex(ValidationError, "unknown or inactive team member"):
            ingest(self.root, self.envelope(), account="alice")

    def use_duel_and_melee_engine(self) -> None:
        self.write("engine.json", {"schemaVersion": 1, "behaviorVersion": 1, "gameTypes": {
            "1v1": {"rounds": 35, "battlefield": [800, 600], "participants": 2},
            "melee": {"rounds": 35, "battlefield": [800, 600], "participants": 2},
        }})

    def catalog_with_game_types(self, **declared: list[str]) -> list[dict]:
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["bots"]
        for entry in catalog:
            if entry["name"] in declared:
                entry["gameTypes"] = declared[entry["name"]]
        self.write("catalog.json", {"schemaVersion": 1, "bots": catalog})
        return catalog

    def testRDA005_IntegrationPositive_declared_game_types_scope_leaderboards_and_advice(self) -> None:
        self.use_duel_and_melee_engine()
        catalog = self.catalog_with_game_types(Alpha=["1v1", "melee", "twinduel"], Charlie=["1v1"])

        _, _, duel_needed = aggregate_game_type([], catalog, "1v1", behavior_version=1)
        melee_board, _, melee_needed = aggregate_game_type([], catalog, "melee", behavior_version=1)

        self.assertEqual({"Alpha 1.0", "Bravo 1.0", "Charlie 1.0"}, {bot for pair in duel_needed["priorityPairs"] for bot in pair["bots"]})
        # Charlie declares only 1v1; Bravo declares nothing and so plays every individual game type.
        self.assertEqual({"Alpha 1.0", "Bravo 1.0"}, {bot for pair in melee_needed["priorityPairs"] for bot in pair["bots"]})
        self.assertEqual(["Alpha 1.0", "Bravo 1.0"], sorted(entry["bot"] for entry in melee_board["entries"]))

    def testRDA005_IntegrationNegative_rejects_a_bot_that_does_not_declare_the_game_type(self) -> None:
        self.use_duel_and_melee_engine()
        self.catalog_with_game_types(Bravo=["1v1"])
        duel = self.envelope()["results"][0]
        melee = self.envelope(battle_id="a290f1ee-6c54-4b01-90e6-d701748f0851")["results"][0] | {"gameType": "melee"}

        outcomes = ingest(self.root, {**self.envelope(), "results": [duel, melee]}, account="alice")

        self.assertIsNotNone(outcomes[0].accepted)
        self.assertIsNone(outcomes[1].accepted)
        self.assertIn("catalog identity `Bravo 1.0` does not declare `melee`", outcomes[1].error)

    def testRDA005_IntegrationPositive_stored_facts_outside_a_bots_game_types_no_longer_rank(self) -> None:
        self.use_duel_and_melee_engine()
        melee = self.envelope()["results"][0] | {"gameType": "melee"}
        self.assertIsNotNone(ingest(self.root, {**self.envelope(), "results": [melee]}, account="alice")[0].accepted)

        self.catalog_with_game_types(Bravo=["1v1"])  # the bot narrows its game types after the fact was accepted
        aggregate(self.root)

        board = json.loads((self.root / "leaderboard/melee.json").read_text(encoding="utf-8"))
        self.assertNotIn("Bravo", [entry["name"] for entry in board["entries"]])
        self.assertEqual(0, sum(entry["battles"] for entry in board["entries"]))

    def testUnitNegative_catalog_game_types_must_be_a_list_of_names(self) -> None:
        for value in ("melee", [], [""], [1]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "gameTypes"):
                normalized_catalog_bots([{"name": "Alpha", "version": "1.0", "status": "active", "gameTypes": value}])

    def testRBC004_IntegrationNegative_catalog_sync_rejects_team_member_without_twinduel(self) -> None:
        team = {"name": "Alpha Team", "version": "1.0", "status": "active", "teamMembers": ["Alpha 1.0", "Bravo 1.0"], "gameTypes": ["twinduel"]}
        bravo = {"name": "Bravo", "version": "1.0", "status": "active"}
        for alpha_types, accepted in ((["1v1", "twinduel"], True), (["1v1", "melee"], False)):
            alpha = {"name": "Alpha", "version": "1.0", "status": "active", "gameTypes": alpha_types}
            with self.subTest(alpha_types=alpha_types):
                if accepted:
                    self.assertEqual(3, len(normalized_catalog_bots([alpha, bravo, team])))
                else:
                    with self.assertRaisesRegex(ValueError, "team member `Alpha 1.0` does not declare `twinduel`"):
                        normalized_catalog_bots([alpha, bravo, team])

    def testRBC004_IntegrationNegative_teams_sharing_a_member_are_never_advised(self) -> None:
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["bots"]
        catalog.extend([
            {"name": "Alpha Team", "version": "1.0", "platform": "Python", "owner": "alpha-owner", "status": "active", "teamMembers": ["Alpha 1.0", "Bravo 1.0"]},
            {"name": "Bravo Team", "version": "1.0", "platform": "Python", "owner": "bravo-owner", "status": "active", "teamMembers": ["Bravo 1.0", "Charlie 1.0"]},
        ])

        _, _, needed = aggregate_game_type([], catalog, "twinduel", behavior_version=1)

        self.assertEqual([], needed["priorityPairs"])

    def testRBC004_IntegrationPositive_catalog_sync_preserves_valid_team_membership(self) -> None:
        source = {
            "schemaVersion": 1,
            "generatedAt": "2026-08-30T12:00:00Z",
            "commit": "source-commit",
            "bots": [
                {"name": "Alpha", "version": "1.0", "status": "active"},
                {"name": "Bravo", "version": "1.0", "status": "active"},
                {"name": "Alpha Team", "version": "1.0", "status": "active", "teamMembers": ["Alpha 1.0", "Bravo 1.0"]},
            ],
        }
        catalog = {"schemaVersion": 1, "source": "https://example.test/bots/index.json", "bots": []}

        synchronized = synchronized_catalog(catalog, lambda _: json.dumps(source).encode("utf-8"))

        entries = {entry["name"]: entry for entry in synchronized["bots"]}
        self.assertEqual([], entries["Alpha"]["teamMembers"])
        self.assertEqual(["Alpha 1.0", "Bravo 1.0"], entries["Alpha Team"]["teamMembers"])

    def testRBC004_IntegrationNegative_catalog_sync_rejects_unknown_team_member(self) -> None:
        source = {
            "schemaVersion": 1,
            "bots": [
                {"name": "Alpha Team", "version": "1.0", "status": "active", "teamMembers": ["Alpha 1.0", "Missing 1.0"]},
            ],
        }
        catalog = {"schemaVersion": 1, "source": "https://example.test/bots/index.json", "bots": []}

        with self.assertRaisesRegex(ValueError, "unknown or inactive team member"):
            synchronized_catalog(catalog, lambda _: json.dumps(source).encode("utf-8"))

    def fetch_with(self, *outcomes: object) -> tuple[bytes | Exception, int, list[int]]:
        """Run the real fetch against scripted responses; return its outcome, request count and waits."""
        with patch("sync_catalog.urlopen", side_effect=outcomes) as request, patch("sync_catalog.time.sleep") as sleep, patch("builtins.print"):
            try:
                outcome: bytes | Exception = fetch_source("https://example.test/bots/index.json")
            except OSError as error:
                outcome = error
        return outcome, request.call_count, [call.args[0] for call in sleep.call_args_list]

    @staticmethod
    def http_error(code: int) -> HTTPError:
        return HTTPError("https://example.test/bots/index.json", code, "scripted", {}, io.BytesIO())

    def testUnitPositive_catalog_fetch_tries_again_after_a_temporary_failure(self) -> None:
        for failure in (self.http_error(503), self.http_error(429), URLError("connection refused"), TimeoutError("timed out"), IncompleteRead(b"")):
            with self.subTest(failure=repr(failure)):
                self.assertEqual((b"{}", 2, [RETRY_DELAYS_SECONDS[0]]), self.fetch_with(failure, io.BytesIO(b"{}")))

    def testUnitNegative_catalog_fetch_does_not_repeat_a_permanent_failure(self) -> None:
        for code in (403, 404):
            with self.subTest(code=code):
                outcome, requests, waits = self.fetch_with(self.http_error(code))
                self.assertEqual((code, 1, []), (outcome.code, requests, waits))

    def testUnitNegative_catalog_fetch_fails_when_the_source_stays_unavailable(self) -> None:
        attempts = len(RETRY_DELAYS_SECONDS) + 1
        for make_failure in (lambda: self.http_error(503), lambda: IncompleteRead(b"")):
            with self.subTest(failure=repr(make_failure())):
                outcome, requests, waits = self.fetch_with(*(make_failure() for _ in range(attempts)))
                self.assertIsInstance(outcome, OSError)
                self.assertEqual((attempts, list(RETRY_DELAYS_SECONDS)), (requests, waits))

    def testRDA003_IntegrationPositive_compaction_preserves_deterministic_projection(self) -> None:
        ingest(self.root, self.envelope(), account="alice")
        aggregate(self.root)
        before = (self.root / "leaderboard/1v1.json").read_text(encoding="utf-8")
        archive = self.root / "archive"
        compact(self.root, before="2026-09-01", archive_root=archive)
        self.assertTrue((archive / "results/raw/2026/08").exists())
        after = (self.root / "leaderboard/1v1.json").read_text(encoding="utf-8")
        self.assertEqual(before, after)

    def testRDA003_IntegrationPositive_current_bans_and_registration_filter_existing_facts(self) -> None:
        ingest(self.root, self.envelope(), account="alice")
        aggregate(self.root)
        self.assertEqual(1, json.loads((self.root / "clients.json").read_text(encoding="utf-8"))["clients"][0]["battles"])
        self.write("bans.json", {"schemaVersion": 1, "bannedAccounts": ["alice"], "disqualifiedBots": []})
        aggregate(self.root)
        self.assertEqual([], json.loads((self.root / "clients.json").read_text(encoding="utf-8"))["clients"])
        self.write("bans.json", {"schemaVersion": 1, "bannedAccounts": [], "disqualifiedBots": []})
        self.write("clients/alice.json", {"schemaVersion": 1, "account": "alice", "clientIds": []})
        aggregate(self.root)
        self.assertEqual([], json.loads((self.root / "clients.json").read_text(encoding="utf-8"))["clients"])

    def testRDA004_E2EPositive_dashboard_references_versioned_projection_and_bot_details(self) -> None:
        page = (ROOT / "site/index.html").read_text(encoding="utf-8")
        script = (ROOT / "site/app.js").read_text(encoding="utf-8")
        self.assertIn("game-type", page)
        self.assertIn("${prefix}/leaderboard/${gameType}.json", script)
        self.assertIn("${entriesPrefix}/bots/", script)
        self.assertIn("data-sort", page)
        self.assertIn("renderEntries", script)
        self.assertNotIn("innerHTML", script, "catalog names are shown as text, never as HTML")

    def testRDA004_IntegrationPositive_a_bot_detail_holds_every_game_type_it_is_ranked_in(self) -> None:
        self.write("engine.json", {"schemaVersion": 1, "behaviorVersion": 1, "gameTypes": {
            "1v1": {"rounds": 35, "battlefield": [800, 600], "participants": 2},
            "melee": {"rounds": 35, "battlefield": [1000, 1000], "participants": 3},
        }})
        ingest(self.root, self.envelope(), account="alice")
        aggregate(self.root)
        for folder in ("leaderboard/bots", "site/data/bots"):
            detail = json.loads((self.root / folder / "Alpha-1.0.json").read_text(encoding="utf-8"))
            self.assertEqual(2, detail["schemaVersion"])
            self.assertEqual(["1v1", "melee"], sorted(detail["gameTypes"]))
            self.assertEqual(1, detail["gameTypes"]["1v1"]["entry"]["battles"], "the 1v1 result is not overwritten by melee")
            self.assertEqual(0, detail["gameTypes"]["melee"]["entry"]["battles"])

    def testArch_result_form_warns_never_to_paste_a_secret(self) -> None:
        form = (ROOT / ".github/ISSUE_TEMPLATE/result-submission.yml").read_text(encoding="utf-8")
        self.assertIn("Never paste a GitHub token, a sign-in code, the `signin.bin` file or any other secret here.", form)

    def testRDA006_IntegrationPositive_aps_weights_each_distinct_pairing_equally(self) -> None:
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["bots"]
        records = []
        for _ in range(9):
            records.append({"gameType": "1v1", "engine": {"behaviorVersion": 1}, "participants": [self.participant("Alpha", rank=1, total_score=100), self.participant("Bravo", rank=2, total_score=0)]})
        records.append({"gameType": "1v1", "engine": {"behaviorVersion": 1}, "participants": [self.participant("Alpha", rank=2, total_score=0), self.participant("Charlie", rank=1, total_score=100)]})

        leaderboard, _, _ = aggregate_game_type(records, catalog, "1v1", behavior_version=1)

        alpha = next(entry for entry in leaderboard["entries"] if entry["name"] == "Alpha")
        self.assertEqual(50.0, alpha["aps"])
        self.assertEqual(10, alpha["battles"])
        self.assertEqual(2, alpha["pairings"])

    def testRDA006_IntegrationNegative_live_ranking_excludes_superseded_and_wrong_epoch_results(self) -> None:
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["bots"]
        catalog[0]["status"] = "superseded"
        catalog.append({"name": "Alpha", "version": "2.0", "platform": "Python", "owner": "alpha-owner", "status": "active"})
        wrong_epoch = {"gameType": "1v1", "engine": {"behaviorVersion": 2}, "participants": [self.participant("Alpha", rank=1, total_score=100), self.participant("Bravo", rank=2, total_score=0)]}

        leaderboard, _, _ = aggregate_game_type([wrong_epoch], catalog, "1v1", behavior_version=1)

        identities = {(entry["name"], entry["version"]): entry for entry in leaderboard["entries"]}
        self.assertNotIn(("Alpha", "1.0"), identities)
        self.assertEqual(0.0, identities[("Alpha", "2.0")]["aps"])
        self.assertEqual(0.0, identities[("Bravo", "1.0")]["aps"])

    def testRDA006_IntegrationPositive_equal_aps_uses_total_identity_order(self) -> None:
        catalog = [
            {"name": "alpha", "version": "1.0", "status": "active"},
            {"name": "Alpha", "version": "1.0", "status": "active"},
        ]

        leaderboard, _, _ = aggregate_game_type([], catalog, "1v1", behavior_version=1)

        self.assertEqual(["Alpha 1.0", "alpha 1.0"], [entry["bot"] for entry in leaderboard["entries"]])

    def testRDA007_IntegrationPositive_visible_ranking_change_advances_publication_time(self) -> None:
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": "2026-09", "lastUpdatedAt": "2026-09-01T00:00:00Z", "snapshots": []})
        published_at = datetime(2026, 9, 13, 10, 30, tzinfo=timezone.utc)

        self.assertTrue(publish_current(self.root, published_at))

        manifest = json.loads((self.root / "site/data/history.json").read_text(encoding="utf-8"))
        self.assertEqual("2026-09-13T10:30:00Z", manifest["lastUpdatedAt"])

    def testRDA007_IntegrationNegative_unchanged_ranking_preserves_publication_time(self) -> None:
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": "2026-09", "lastUpdatedAt": "2026-09-01T00:00:00Z", "snapshots": []})
        publish_current(self.root, datetime(2026, 9, 13, 10, 30, tzinfo=timezone.utc))

        self.assertFalse(publish_current(self.root, datetime(2026, 9, 13, 11, 30, tzinfo=timezone.utc)))

        manifest = json.loads((self.root / "site/data/history.json").read_text(encoding="utf-8"))
        self.assertEqual("2026-09-13T10:30:00Z", manifest["lastUpdatedAt"])

    def testRDA007_IntegrationPositive_changed_writers_explicitly_dispatch_pages(self) -> None:
        ingest_workflow = (ROOT / ".github/workflows/ingest.yml").read_text(encoding="utf-8")
        catalog_workflow = (ROOT / ".github/workflows/sync-catalog.yml").read_text(encoding="utf-8")
        pages_workflow = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")

        for workflow in (ingest_workflow, catalog_workflow):
            self.assertIn("actions: write", workflow)
            self.assertIn("gh workflow run pages.yml --ref main", workflow)
            self.assertIn("site_changed", workflow)
        self.assertIn("cron: '41 * * * *'", pages_workflow)
        self.assertIn("git diff --quiet", pages_workflow)
        self.assertIn("deploy=false", pages_workflow)

    def testRDA007_IntegrationNegative_snapshot_alone_preserves_publication_time(self) -> None:
        aggregate(self.root)
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": "2026-08", "lastUpdatedAt": "2026-08-20T12:00:00Z", "snapshots": []})

        rollover(self.root, datetime(2026, 9, 1, tzinfo=timezone.utc))

        manifest = json.loads((self.root / "site/data/history.json").read_text(encoding="utf-8"))
        self.assertEqual("2026-08-20T12:00:00Z", manifest["lastUpdatedAt"])

    def testRDA007_IntegrationPositive_detects_ranking_regenerated_outside_publication(self) -> None:
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": "2026-09", "currentDataHash": None, "lastUpdatedAt": "2026-09-01T00:00:00Z", "snapshots": []})
        publish_current(self.root, datetime(2026, 9, 1, tzinfo=timezone.utc))
        catalog = json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))
        catalog["bots"].append({"name": "Delta", "version": "1.0", "platform": "Python", "owner": "delta-owner", "status": "active"})
        self.write("catalog.json", catalog)
        aggregate(self.root)

        self.assertTrue(publish_current(self.root, datetime(2026, 9, 13, 12, tzinfo=timezone.utc)))

        manifest = json.loads((self.root / "site/data/history.json").read_text(encoding="utf-8"))
        self.assertEqual("2026-09-13T12:00:00Z", manifest["lastUpdatedAt"])

    def testRDA008_IntegrationPositive_rollover_copies_each_missing_month_byte_for_byte(self) -> None:
        aggregate(self.root)
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": "2026-08", "lastUpdatedAt": "2026-08-20T12:00:00Z", "snapshots": []})
        source = (self.root / "site/data/leaderboard/1v1.json").read_bytes()

        self.assertTrue(rollover(self.root, datetime(2026, 10, 1, tzinfo=timezone.utc)))

        self.assertEqual(source, (self.root / "site/data/snapshots/2026-08/leaderboard/1v1.json").read_bytes())
        self.assertEqual(source, (self.root / "site/data/snapshots/2026-09/leaderboard/1v1.json").read_bytes())
        manifest = json.loads((self.root / "site/data/history.json").read_text(encoding="utf-8"))
        self.assertEqual(["2026-08", "2026-09"], [item["month"] for item in manifest["snapshots"]])
        self.assertEqual("2026-08-20T12:00:00Z", manifest["lastUpdatedAt"])

    def testRDA008_IntegrationPositive_first_rollover_initializes_without_backfill(self) -> None:
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": None, "lastUpdatedAt": "2026-09-01T00:00:00Z", "snapshots": []})

        self.assertTrue(rollover(self.root, datetime(2026, 9, 13, tzinfo=timezone.utc)))

        manifest = json.loads((self.root / "site/data/history.json").read_text(encoding="utf-8"))
        self.assertEqual("2026-09", manifest["currentMonth"])
        self.assertEqual([], manifest["snapshots"])

    def testRDA008_IntegrationPositive_rollover_recovers_an_identical_partial_copy(self) -> None:
        aggregate(self.root)
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": "2026-08", "lastUpdatedAt": "2026-08-20T12:00:00Z", "snapshots": []})
        source = self.root / "site/data/leaderboard/1v1.json"
        partial = self.root / "site/data/snapshots/2026-08/leaderboard/1v1.json"
        partial.parent.mkdir(parents=True)
        partial.write_bytes(source.read_bytes())

        self.assertTrue(rollover(self.root, datetime(2026, 9, 1, tzinfo=timezone.utc)))

        self.assertTrue((self.root / "site/data/snapshots/2026-08/bots/Alpha-1.0.json").is_file())

    def testRDA008_IntegrationNegative_rollover_refuses_to_overwrite_a_snapshot(self) -> None:
        aggregate(self.root)
        self.write("site/data/history.json", {"schemaVersion": 1, "currentMonth": "2026-08", "lastUpdatedAt": "2026-08-20T12:00:00Z", "snapshots": []})
        self.write("site/data/snapshots/2026-08/leaderboard/1v1.json", {"different": True})

        with self.assertRaisesRegex(ValueError, "immutable"):
            rollover(self.root, datetime(2026, 9, 1, tzinfo=timezone.utc))

    def testUnitPositive_snapshot_check_accepts_additive_manifest_entries(self) -> None:
        august = {"month": "2026-08", "updatedAt": "2026-08-20T12:00:00Z", "path": "data/snapshots/2026-08"}
        september = {"month": "2026-09", "updatedAt": "2026-09-20T12:00:00Z", "path": "data/snapshots/2026-09"}

        self.assertEqual([], changed_manifest_entries(None, [august]))
        self.assertEqual([], changed_manifest_entries([august], [august, september]))

    def testUnitNegative_snapshot_check_rejects_edited_or_removed_manifest_entries(self) -> None:
        august = {"month": "2026-08", "updatedAt": "2026-08-20T12:00:00Z", "path": "data/snapshots/2026-08"}
        september = {"month": "2026-09", "updatedAt": "2026-09-20T12:00:00Z", "path": "data/snapshots/2026-09"}
        edited = {**august, "updatedAt": "2026-08-21T12:00:00Z"}

        self.assertEqual(["site/data/history.json snapshot entry 2026-08"], changed_manifest_entries([august, september], [september]))
        self.assertEqual(["site/data/history.json snapshot entry 2026-08"], changed_manifest_entries([august], [edited]))
        self.assertEqual(["site/data/history.json snapshot entry 2026-08"], changed_manifest_entries([august], None))

    def testRDA009_E2EPositive_dashboard_selects_current_or_archived_data(self) -> None:
        page = (ROOT / "site/index.html").read_text(encoding="utf-8")
        script = (ROOT / "site/app.js").read_text(encoding="utf-8")

        self.assertIn('id="ranking-period"', page)
        self.assertIn("data/history.json", script)
        self.assertIn("snapshot.path", script)
        self.assertIn("ranking data last updated", script)
        self.assertIn("if (request !== latestLeaderboardRequest) return;", script)

    def testRDA009_E2ENegative_dashboard_marks_archived_rankings_read_only(self) -> None:
        page = (ROOT / "site/index.html").read_text(encoding="utf-8")
        script = (ROOT / "site/app.js").read_text(encoding="utf-8")

        self.assertIn("read-only month-end snapshot", page)
        self.assertIn("archiveNotice.hidden = !snapshot", script)

    def testRBC005_IntegrationPositive_changed_catalog_is_written_for_publication(self) -> None:
        source = {"schemaVersion": 1, "generatedAt": "2026-09-13T12:00:00Z", "commit": "new", "bots": [{"name": "Alpha", "version": "2.0", "status": "active"}]}
        self.write("catalog.json", {"schemaVersion": 1, "source": "https://example.test/bots/index.json", "sourceCommit": "old", "sourceGeneratedAt": "2026-09-01T00:00:00Z", "bots": []})

        self.assertTrue(sync(self.root, lambda _: json.dumps(source).encode("utf-8")))

        self.assertEqual("new", json.loads((self.root / "catalog.json").read_text(encoding="utf-8"))["sourceCommit"])

    def testRBC005_IntegrationNegative_unchanged_catalog_skips_rewrite_and_aggregation(self) -> None:
        source = {"schemaVersion": 1, "generatedAt": "2026-09-13T12:00:00Z", "commit": "same", "bots": [{"name": "Alpha", "version": "1.0", "status": "active", "teamMembers": []}]}
        self.write("catalog.json", {"schemaVersion": 1, "source": "https://example.test/bots/index.json", "sourceCommit": "same", "sourceGeneratedAt": "2026-09-13T12:00:00Z", "bots": source["bots"]})

        self.assertFalse(sync(self.root, lambda _: json.dumps(source).encode("utf-8")))

        workflow = (ROOT / ".github/workflows/sync-catalog.yml").read_text(encoding="utf-8")
        self.assertIn("skipping aggregation", workflow)
        self.assertIn("rumble-publication-writer", workflow)


if __name__ == "__main__":
    unittest.main()
