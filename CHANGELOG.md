# Changelog

## Unreleased

- Try the bot catalog download again after a temporary server or network failure, instead of failing the scheduled synchronization on the first one.
- Register a participant from an issue titled `[register]`, as the desktop program and `rumble register` do: a workflow adds the account's registration with a client ID and replies with it, and registering again returns the same ID. Before, the public Rumble registered only by a reviewed pull request, so a new participant could not register from the program.
- Pin engine behavior version 2, the version of Tank Royale 1.4.0, the desktop program's Rumble menu and rumble-client 0.5.0. The team survival scoring changed with it, so the live rankings start a new period from zero; results of version 1 stay in the data and in the September and October month snapshots.
- Label a result issue whose title starts with `[result]` when it is opened, because the desktop program and `rumble contribute` open it as the contributor, who cannot set a label. Before, such results were never read.
- Hold a result batch open instead of rejecting it when the fault is in the Rumble's own data, such as an invalid catalog or a missing moderation file: rejecting a whole batch stops the contributor's program from sending, so only a fault in the batch itself does that now. The run fails visibly and the batch is read again once the data is repaired.
- Reject only the one result whose completion time does not start with a `YYYY-MM-DD` date, instead of the whole batch.
- Keep each game type in a bot's own ranking file: a bot ranked in several game types showed only the last one.
- Show bot names on the rankings dashboard as text, never as HTML, and warn on the result form never to paste a token, a sign-in code or another secret.
- Rank each bot only in the game types its catalog entry declares (`gameTypes`), in leaderboards, matchmaking advice and result validation; an entry without declared game types still plays every game type of its kind.

- Show a public Beta notice with a feedback link at the top of the rankings dashboard.
- Make catalog-driven ranking publication change-aware, explicitly deploy changed generated site data, expose ranking freshness, and add immutable cumulative month-end snapshots selectable from the dashboard.
