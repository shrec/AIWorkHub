# Changelog

All notable changes to AIWorkHub are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project has
noted by package/extension version and release tag.

## [Unreleased]

## [0.13.62] - 2027-01-01

### Highlights

- **Twenty-three parts of AIWorkHub were audited, and 112 defects are fixed.** Each defect was first proven by a failing test, and those tests stay in the suite.
- **Your repositories tell AIWorkHub what goes wrong, and hear about the fix.** You run a small Exchange server on your own network. One setting joins every repository on the computer. A repeated tool failure is reported by itself, without prompts, code or paths, and the repository that reported it hears which version fixes it.
- **The Claude hooks work in every project.** In a project without AIWorkHub in its own Python, a finished worker did not wake the manager, conversations were not stored, and nothing was restored after a compaction. No message said so.
- **Several finished cards are accepted side by side.** The main branch is locked only while a change is copied and committed, not during the checks. An automatic accept survives a restart of the server.
- **Workers start sooner.** The worker's copy of the repository is checked out in parallel. For 3 409 files this took 8 to 24 seconds and now mostly takes 3 to 8.
- **A waiting card starts by itself.** A card that was refused for a passing reason, such as no free slot, is tried again when its wait is over. Before, it could wait until somebody launched it.
- **A busy database no longer blocks a finished card.** When the task database was locked for a moment, a card with green tests could end as failed. Now the last step is tried again.
- **Manager Chat keeps your message.** A message sent while the session was changing over could disappear. A provider that crashed could hold the turn for up to an hour; now you see the reason at once. A second window no longer closes the conversation of the first.
- **The dashboard shows correct numbers.** The KPI page counted reviewers and running tasks in the workers' success rate, and the Tool Use page listed many successful calls as not successful.
- **A new test failure no longer passes as an old one.** Two cases of the same parametrized test could be taken for one, so a failure that the change had caused counted as already known.
- **A restart of the computer no longer costs finished work.** When the process that watches a worker disappears, nobody sees how the worker ended, and this used to count as a failure. Now a worker that had already written its result goes to review without a second paid run, and the edits of an unfinished one are carried into its retry.

### Added

- Exchange: the setting **Use this server for every repository on this computer** stores the server's address and key once. A repository that you open later joins by itself
- Exchange: while the server cannot be reached, a repository tries again every minute. Before, it waited 10 minutes
- Exchange: a repository reports repeated failures of AIWorkHub's own tools once a day. It sends the name of the tool, the name of the error, the number of failures and the lost seconds, and nothing else
- Exchange: in the AIWorkHub repository the reported problems become NeedFix rows. When a release contains the fix, the repository that reported the problem hears the version and can confirm it
- Exchange: the manager learns at its first contact how to report a problem and how to confirm a fix. The Exchange tools are not in the short tool list, so the description of `aiworkhub_manager_call` now names them, and a search for "exchange" finds them. `docs/EXCHANGE.md` is the guide for people
- The Exchange server in this repository has new pages with a light and a dark theme, and `exchange_server/autostart.py` starts it when you sign in to Windows. The first page lists only the open problems, and the numbers of each repository are at most 30 seconds old
- When a run of the whole test suite in idle time is red, the manager is woken with the names of the failing tests (NF-2026-03381)
- A dependent card whose launch was refused for a passing reason is launched again when its wait is over. Before, this happened only at the next accept or server start (NF-2026-03365)
- A denied compound command says that no part of it ran (NF-2026-03330)
- A finished accept that is still in its follow-up steps says so, so nobody starts it a second time (NF-2026-03332)
- A test that reads the package source as data runs at every accept that changes the package (NF-2026-03371)
- `safe_to_reload` also counts the accepts and finalizations that run inside the server, so a window reload does not cut them off (NF-2026-03372)
- A seeded simulation test shows that no waiting card waits forever (NF-2026-03329)

### Changed

- Clean cards are validated side by side. The main branch is locked only for the promotion and the commit (NF-2026-03356)
- The worker's worktree is checked out by several git processes at once (NF-2026-03375)
- Preparing a launch no longer parses files again that did not change. The last step needs 1.8 instead of 3.4 seconds of processor time (NF-2026-03376, NF-2026-03378)
- When a card changes a module that many files import, the search for its neighbour tests parses only the files that are unclear. This saves 12 to 16 seconds per accept (NF-2026-03342)
- Manager Chat's status and event requests use a check that was already made. They took 0.5 to 1 second, and 6 to 13 seconds in the slowest cases (NF-2026-03363)
- An idle wait for callbacks takes the write lock of the database only when there is something to write (NF-2026-03339, NF-2026-03368)
- The hook command starts AIWorkHub's module from the Python cache; it used to compile about 4 000 lines at every guarded tool call (NF-2026-03361)
- The tool guard refuses `echo ... > file` on an indexed file and `kill $(pgrep ...)`. It allows three harmless searches that it used to refuse: Grep limited to files that are not indexed, `git grep -- path` on such files, and `find -maxdepth 1` (NF-2026-03360)

### Removed

- The tools `aiworkhub_repo_list`, `aiworkhub_repo_switch` and `aiworkhub_router_known_repositories`, and the list of repositories in the dashboard. A session works with the repository that its window opened (NF-2026-03335, NF-2026-03344, NF-2026-03345)

### Fixed

Hooks:

- The callback wake, the conversation capture and the brief after a compaction work when the project's Python does not have AIWorkHub (NF-2026-03359)
- A file named `json.py`, `shlex.py` or `sqlite3.py` in the project's top folder no longer stops the hooks (NF-2026-03361)
- The Stop hook no longer asks for a decision about a card that is already being accepted, also while the accept waits for a free place on the computer (NF-2026-03348, NF-2026-03401)

Accepting a card:

- A card that changes a read-only file can be accepted. Before, every accept of such a card was refused
- A server restart no longer cancels automatic accepts that had not begun yet (NF-2026-03326)
- The commit of an accept waits when another git process holds the index. Before, the change could stay in the main tree without a commit (NF-2026-03351)
- A finished accept whose wake could not be written is announced again (NF-2026-03352)
- When a check that is repeated under the lock changes the candidate's files, the accept is refused before anything is copied (NF-2026-03354)
- Only a run of a whole test file with pytest counts as proof for a neighbour test. A lint command that named the same file used to count too. Native tests are selected again (NF-2026-03341)
- A promotion by hand records its evidence, so its lesson can be stored (NF-2026-03327)
- A refused promotion by hand names everything that is wrong at once, and a finding may name the file that fixed it (NF-2026-03389)
- A change to the files that confine a worker always counts as a change of the sandbox and needs a security review
- A comment that contains a closing parenthesis no longer hides the imports after it when neighbour tests are chosen
- A clean card whose worker was interrupted and continued is accepted by itself. The automatic accept used to refuse it (NF-2026-03402)
- The result of an accept that runs in the background always wakes the manager. It was dropped because the card was already closed, and the manager could wait for hours (NF-2026-03412)

Validation:

- A failed test is identified by its whole name, also when a parameter contains ` - ` (NF-2026-03350, NF-2026-03355)
- The reasons of skipped tests are printed whatever `-r` option the command has, and a skip that was in a fixture before the change stays allowed (NF-2026-03337, NF-2026-03338)
- When a worker's folder cannot run programs, the report names the real cause, and a cause that can pass by itself is tried once more (NF-2026-03331)
- When a command needs files that an earlier command of the same list built, the list is not split. The result of the build used to be reused from an earlier run while the next command ran in a new tree without the built files (NF-2026-03383)
- A card with a failed check is returned to its worker by itself also when it was launched without a named model. Python's harmless warning about a path in the sandbox no longer fills the last lines of the output, where the real error belongs (NF-2026-03386)
- The host check notices when the target of a linked test file changed, and `.` works as its test folder (NF-2026-03353)
- An automatic return compares with the base that was really tested, does not run during an accept of the same card, and uses a second way to wake the manager when the first one fails (NF-2026-03343)
- A failed check records the commit on which it ran. A test that was already red on main used to be blamed on the card (NF-2026-03400)
- A deleted module that is still in the quality baseline no longer blocks a launch (NF-2026-03347)
- A validation command that is refused because of an unquoted operator, such as `|` or `>`, gets the quoted form that works in the reply

Starting workers:

- After very many refusals of one card the calculation of the next wait failed, and no waiting card was started any more. Waiting behind another card is no longer counted as a failure, and an edit of a card made at the same moment is kept (NF-2026-03364)
- A launch that fails after the worker process started ends that process. A card that was changed during its launch is not started with its old write list (NF-2026-03358)
- A change made in the project while the worker's copy is being built is kept, and a copy that failed is cleaned up (NF-2026-03377)
- A card whose `materialize` pattern covers a whole folder no longer copies the git-ignored files in it, such as keys and databases, into the worker's tree. They are copied only when the pattern names their place. The reply to a new card lists what was left out (NF-2026-03382)
- A `deny_read` pattern may cover a whole large folder. The folder is denied as one entry; before, a folder with more than 1 024 files was refused (NF-2026-03388)
- Cancelling a running card and changing it works in one call. The call waits up to 15 seconds for the worker to end; before, it was refused and had to be repeated
- A card that is sent a second time is recognised as the same card also when the server had raised its risk tier. The check before the creation refuses what the creation refuses, and a refused list names the limit and the entry (NF-2026-03405)
- The queue for heavy work keeps giving out its extra places after the clock of the computer was set back, and waiting benchmarks run in the order in which they came (NF-2026-03404)
- Turning a NeedFix into a card understands the usual other words, such as `medium` for the difficulty and `P2` for the priority. A wrong plan is refused at once; before, this could take up to 25 seconds (NF-2026-03407)

After a restart or a lost supervisor:

- `aiworkhub_agent_retry_finalization` finishes a request whose worker exit nobody saw, when the worker and its supervisor are proven dead. The evidence says that the exit is unknown. A candidate without the provider's final result needs the manager's decision and is never accepted by itself (NF-2026-03384)
- When the process that finishes a card dies together with the worker, the card is recorded as lost and keeps its edits. It used to end as `finalize_failed`, and the next attempt started from nothing (NF-2026-03387)
- The advice for a blocked card compares the work of two cards, not only their topic. A lost card was advised to give way to another card that only had the same topic (NF-2026-03385)

Task database and background service:

- A lock timeout in the last step of a card is tried again and no longer blocks the card (NF-2026-03369)
- After a window reload the first call no longer checks the whole task database again when a recent check was good. With a database of 1.1 GB that call took up to 28 seconds, and VS Code reported a timeout (NF-2026-03394)
- The clean-up of old records and the opening of the database no longer hold or miss the write lock at the wrong moment (NF-2026-03373, NF-2026-03374)
- The background thread that finishes cards survives an unexpected error, and its health report shows a scan that hangs or failed (NF-2026-03370)
- A lost callback is announced again, and a wake that must wait for its hourly limit waits without repeated attempts (NF-2026-03339, NF-2026-03340)
- Every MCP call gets an answer, also when the reply cannot be encoded or a request is nested very deeply. Such a call could stay without an answer or end the server's read loop (NF-2026-03357)
- The Codex chat in VS Code no longer hangs when AIWorkHub cannot write its small record of the open thread for a moment, for example while a virus scanner holds the file
- The regular check of the callback service takes the write lock only when there is something to do. The panel makes this check about every 35 seconds, and it could wait up to a minute behind another writer (NF-2026-03409)

Manager Chat:

- A message that waits behind a session change is not lost, one damaged session record no longer breaks the status, and the wait for a wake no longer polls several times a second (NF-2026-03362)
- When the provider's process exits, the turn ends with its exit code and the last lines of its error output. On Windows each turn also releases its job handle (NF-2026-03367)
- A second window no longer closes a conversation that the first window is still using. A Stop that you press while the chat moves to a new session is obeyed, and a restart no longer causes a change of session that nobody needs (NF-2026-03398)
- Two windows no longer lose or number twice an entry of the chat's log, half of a split emoji no longer ends the turn, and pasted text with a line such as `decisions:` no longer pushes your messages out of the handoff (NF-2026-03397)
- The chat panel asks for its status about every 10 seconds, and the answer could wait 20 seconds or longer for the conversation database. It no longer reads that database (NF-2026-03392)
- A Claude conversation is stored in one write per group of messages. It took two or three writes per message, and every reader waited for them (NF-2026-03393)

Storage:

- The storage cleaner keeps a workspace that a waiting card or a review still needs, and a scratch folder in which something was edited recently (NF-2026-03379, NF-2026-03380)
- On Linux and macOS with Python 3.12, a card's clean-up no longer fails when the storage cleaner removed the same file a moment earlier

Dashboard:

- The KPI page counts accepted and rejected runs as finished runs, and its rates count only the runs of workers. Runs of reviewers and tasks that were still running used to lower them, and missing data was shown as zero (NF-2026-03395, NF-2026-03399)
- The Tool Use page shows how the calls really ended. Many successful calls were listed as not successful (NF-2026-03396)
- A chart by day stays inside its card, also with 100 days or more

Source Graph and metrics:

- `hotspots`, `complexity` and `bottlenecks` answer when the query is a folder, and no row is skipped between two pages (NF-2026-03336)
- The start of Source Graph is reported as successful when its service runs. An index that is behind has its own field, `index_ok`
- The quality metrics read review findings and escaped defects from the place where they are stored (NF-2026-03328)
- The search for the change that caused a defect names a commit only for lines that this commit changed itself (NF-2026-03366)
- The view of a candidate names its sealed copy when the worktree is gone (NF-2026-03333)
- A search target may be the beginning of a file name, such as `tests/test_audit_`. A refused path names the nearest real ones, also when a card names a file that does not exist (NF-2026-03406, NF-2026-03411)
- The next page of a search may ask for another size. Before, its page mark was refused as invalid (NF-2026-03408)
- A request for lines after the end of a file is answered with the number of lines that the file has (NF-2026-03410)

Release of this repository:

- One unreadable answer no longer ends the watch over a CI run, a CI job that reached its time limit is named, and a test that leaves something behind fails under its own name (NF-2026-03323, NF-2026-03324, NF-2026-03325)
- A release run goes on by itself when a test worker crashes. The crashed test runs again alone, and the tests that already passed are not repeated. They are also kept when only a test file was corrected (NF-2026-03403)
- The temporary files of an earlier test run are deleted only after the new run has passed. Before, their deletion could stop a release as a hang. When the tests hang before the first one starts, the report names the place in the code (NF-2026-03413)

## [0.13.61] - 2026-12-29

### Highlights

- **CMake projects no longer need a promotion by hand.** The coordinator's `cmake --preset` check could fail on every card with a `pkgRedirects` error although the worker's own check was green. Cards that are already running or were returned heal by themselves after the update.
- **A merge conflict returns to its worker by itself.** When two cards change the same lines, the second one goes back with the conflicting files named and continues from there. Before, it waited for the manager.
- **A paid review is not lost over one small remark.** A low finding without a usable location stays in the review as a note.
- **A card that could not start is refused when you create it.** On Windows the files of a card's read folders are copied for the worker, and a folder that was too large stopped the card only at launch, without a reason. Now the creation refuses it and names the largest file. The limit grew from 32 to 256 MiB.
- **Work done before a lost provider connection is kept.** When the connection to the model drops, the next worker continues from the files of the interrupted run. One new file next to them, or a commit on main, could throw all of it away.
- **A worker no longer pays for an advisor that is not stronger than itself.** An Opus worker had an Opus advisor; in one large project that was about 18 % of the cost of its attempts, with no better result.
- **A worker learns about a failing host-only test before it stops.** Some tests cannot run in the worker's sandbox and are skipped there. They ran only after the worker had stopped, so every failure cost a second paid attempt. Now they run on the host while the worker can still fix the code.
- **A wrong folder in a card's write list is noticed.** When a listed file does not exist but the repository has a file of the same name elsewhere, the reply shows where it is. Before, the worker ran and could only stop.
- **The idle-time test suite works in every project.** It starts without AIWorkHub in the project's own Python, and the tests run as they do in your terminal. In 0.13.60 the server's settings could turn green tests red.

### Added

- The reply of a card creation names each `allowed_writes` file that does not exist while git tracks the same file name in up to three other places (`allowed_writes_elsewhere`). It is a hint, not a refusal, because a card may create a new file (NF-2026-03303)
- When a worker's validation run skips tests because of its sandbox, AIWorkHub runs these tests on the host and gives the result to the same worker. It does this at most three times per attempt. The result is a hint: the check after the worker stops still decides (NF-2026-03312)
- `aiworkhub_worker_exit_preflight` also runs the `lint` and `typecheck` checks that the repository declares in `.aiworkhub/quality.json`, when they apply to the changed files. A type error is found while the worker can still fix it; before, the card came back after the worker had stopped. An unchanged candidate is not checked twice, and a tool that cannot run is reported, not counted as an error (NF-2026-03311)

### Changed

- A card whose candidate conflicts with a change that landed meanwhile goes back to its worker by itself, with the conflicting files named. It keeps the limits of the other automatic returns, and a second identical conflict stays with the manager (NF-2026-03309)
- On Windows the read folders of a card may hold up to 256 MiB together, was 32 MiB. Copying, comparing and deleting took 0.6 s for 32 MiB and 2.6 s for 256 MiB on a slow disk (NF-2026-03302)
- The release cut of this repository creates the tag only after CI is green on the pushed commit. A stopped cut undoes its own version bump, and the next run repeats only what is not proven yet (NF-2026-03193, NF-2026-03197, NF-2026-03300, NF-2026-03301)
- A worker gets the configured advisor only when the advisor is a stronger model than the worker. The `opus` setting still gives Sonnet and Haiku workers an Opus advisor
- The stored record of an attempt no longer contains the list of every file in the worktree, which took several megabytes per attempt in a large project. The list stays in the request's own file (NF-2026-03316)
- The whole-tree copy of a native build takes up to 50 000 tracked files, was 20 000. A refusal names the largest folders and the `native_exclude` setting that leaves a folder out (NF-2026-03318)

### Fixed

- A returned card starts again when main changed a large file that its candidate had changed too. The two versions are merged as they are for small files; before, the launch was refused and the card stayed blocked (NF-2026-03317)
- A card whose candidate the manager merged into main by hand while it was still being checked no longer ends as failed (NF-2026-03319)
- A finished check or accept always removes its "running" mark on Windows. When another process was reading the mark at that moment, the removal failed, and the card waited for a run that was already over (NF-2026-03321)
- A launch that the manager cancels while its worktree is still being prepared is recorded as `cancelled`. It used to be recorded as `finalize_abandoned`, which looks like a fault (NF-2026-03320)
- An interrupted attempt is carried into its retry when the worker had created a new file under a `**` pattern, or when main got a commit to a changed file. The whole attempt used to be dropped (NF-2026-03315)
- The process event of a failed worker records the failure class and what decided it, so a retried attempt can be explained afterwards (NF-2026-03315)
- A retained successful attempt can be recovered for rework again. The check compared two different forms of the same worktree record and refused every real one (NF-2026-03316)
- A launch that fails reports its own error when the clean-up after it is refused too. Before, only the clean-up was named (NF-2026-03177)
- `cmake --preset` no longer fails in the coordinator's check with "Unable to (re)create the private pkgRedirects directory" on a card that was launched before the update or was returned for rework. Such a card still held built programs that an earlier version had copied into its worktree. The card's own build rewrote them, they counted as its changes, and the build folder lost its write permission. Keep `.aiworkhub/runtime/validation_inputs_learned.json`: it is how these programs are recognised (NF-2026-03306)
- A read folder that the launch would refuse is refused when the card is created. The refusal names the largest file and says what to do (NF-2026-03302)
- A worker process that exits while the running ones are counted leaves the table in the same pass. It could stay listed until the next call
- The whole test suite in idle time starts in a project whose interpreter does not have AIWorkHub installed, and its tests no longer see the `AIWORKHUB_*` environment of the MCP server (NF-2026-03305)
- A finished review is kept when one low finding cannot be tied to a changed line or cites a file the change did not touch. Before, the whole review was refused and paid for again. Medium and higher findings are still refused without a location (NF-2026-03191, NF-2026-03125)
- A file that another program is reading for a moment no longer makes AIWorkHub's own replacement of it fail on Windows. Every module now waits and tries again the same way (NF-2026-03194)
- Text search in Source Graph finds a match in a file that is not UTF-8. The first index refresh after the update rebuilds the text index once
- A failed native check names the path that was refused and the reason, and a merge refusal says which call returns the card for rework
- A promotion by hand can name the review findings that its commit fixed. Every named finding used to be refused as not touched by the commit (NF-2026-03310)
- The storage cleaner no longer files a NeedFix in a folder where AIWorkHub was never set up (NF-2026-03304)

## [0.13.60] - 2026-12-28

### Highlights

- **Projects no longer stop on a full counter.** On Windows a worker process that had already exited could still be counted as running, until no worker or reviewer could start. The exit code decides now, and a full counter names the requests that hold it.
- **Running workers survive a renewed Claude login.** When the login on your machine is renewed during a run, the isolated worker gets the new one. Before, the run ended.
- **Source Graph sees who uses what across Python files.** Of the calls written `module.function()` in this repository it linked 4 % to their definition and now links 98 %; of the imported names that product files use, 35 % and now 99 %. An impact question names the real callers and the readers of a constant. A full index build takes less than half the time.
- **The index no longer saturates the disk.** A refresh that finds nothing changed writes nothing, a refresh of a few files makes about a sixth of the disk writes it made before, and the next index generation starts from the previous one.
- **More of the routine work left the model.** A new card gets its related tests by itself, a manager correction is edited in a prepared copy and passed by path, and the Linux test replay takes a candidate and a patch.
- **Measure what AIWorkHub adds.** `scripts/model_uplift.py` gives a model the same tasks with and without AIWorkHub and compares the results.
- **Native builds say why they failed.** A failed compiler or CTest check carries the lines with the reason, a check can read which files the candidate changed, and a project can keep large tracked data folders out of the build copy.
- **Two accepts at the same time no longer mix.** The tree that proves a candidate is built again when another accept changes one of its files in the meantime.
- **Native projects are accepted much faster.** A validation build uses the idle processor cores, a ccache you register once keeps the next worktree's build warm, and the worktree of a 1 GB repository is ready in about 20 seconds instead of 80 to 90.
- **A red main branch is found and named.** The whole test suite can run in idle time; a test that turned red is traced to the commit that broke it, and it is no longer blamed on the next card.
- **Fewer paid repeats.** A check that fails only under load is repeated without a model, a broken build environment is no longer sent to a worker as a code fault, and one refused write of a status file no longer ends a healthy worker run.

### Added

- The whole test suite can run by itself in idle time on the latest commit. It gives way to cards, continues later, and traces every newly red test to the commit that broke it, with one NeedFix for each such commit. A project turns it on with `.aiworkhub/config/post_land_suite.json`; see `docs/VALIDATION_LANE.md` (NF-2026-03186, NF-2026-03293)
- `scripts/model_uplift.py`: runs the same tasks with and without AIWorkHub and reports the difference for each model (NF-2026-03215)
- A manager correction can be edited in a prepared copy of the candidate and passed as `patch_path`; the manager no longer types the patch into the call (NF-2026-03221)
- The Linux test replay recipe can test a sealed candidate and a patch on top of it (NF-2026-03218)
- `release_metadata.py project-notes`: the changelog section fills the extension changelog and both READMEs, and the release cut runs it (NF-2026-03222)
- `native_exclude`: tracked data folders that the whole-tree copy of a native build leaves out (NF-2026-03206)
- `AWH_CHANGED_PATHS_FILE`: a check command can read which files the candidate changed (NF-2026-03208)
- A registered ccache serves the native builds of every fresh validation worktree: 540 compilations took 199 s cold and 74 s in the next worktree. See `docs/VALIDATION_LANE.md`
- A full launch counter names the requests that hold its slots (NF-2026-03203)
- `calls` and `impact` list who reads a constant or passes a function on, as `incoming_reads`; a constant can be asked for by its name

### Changed

- The choice of tests by changed lines no longer adds the same 341 test files to every change. A test that starts a small Python child or was skipped is chosen only when something it uses changed (NF-2026-03192)
- A card made from a NeedFix gets the related tests in its write scope by itself (NF-2026-03216)
- A NeedFix with a long description becomes a card with an objective and acceptance items instead of being refused (NF-2026-03223)
- The recipe hint and the compaction rules reach every manager session (NF-2026-03214)
- Four more tools that a manager uses in every session are loaded from the start (NF-2026-03221)
- A pushed release cut waits for its CI run and says what failed (NF-2026-03219)
- An automatic index refresh repeats only the work its changed files need (NF-2026-03199)
- The next index generation starts from the retired one and writes only the blocks that differ (NF-2026-03195)
- The launch check resolves the import closure once per card (NF-2026-03204)
- A failed native build or CTest check carries the lines that say why it failed (NF-2026-03209)
- A native build in a validation run uses the idle processor cores; with a Makefiles generator it compiled one file at a time
- The worktree of a large repository is ready much sooner: on a 1 GB checkout 88 s became 16 s for a worker and 80 s became 23 s for an accept
- A full index build reads the calling files on several cores: 590 s became 237 s on this repository, both on the same busy machine
- When a caller cannot be attributed to one definition, `calls` and `impact` name the files to look in
- The wake of a background accept carries its outcome, and an empty wait says that the session is woken by itself, so a manager no longer polls (NF-2026-03228)
- The review packet shows the callers of every changed symbol with their lines, so a reviewer reads what the change touches instead of searching for it (NF-2026-03224)
- A manager edits a file in one call instead of a prepare and an apply call, and the tools a manager uses on every card are always loaded, so a session no longer spends a turn to load them again after each compaction (NF-2026-03226)
- The cheapest worker is chosen by comparing the same kind of work, reviews with reviews and implementation with implementation, and a route without recent runs is priced from the published prices instead of being put last. In two hosted projects reviews stayed on the model that costs three times more per review. A model that measurably fails as often as it succeeds at that kind of work goes last, however cheap it is (NF-2026-03236)
- After a compaction a session is told which manager tools can be loaded and to load one only when it is about to use it. Before that the reminder listed twelve tools and sessions loaded all of them at once, used or not. The reminder also names the one-call edit and asks for independent lookups in one turn (NF-2026-03227)

### Fixed

- A check that is red only while the computer is loaded no longer costs a paid worker. The failed tests are run once more alone; when they pass, the card gets one new validation instead of a return (NF-2026-03198)
- When the first failing command of a check also fails on the main branch, the commands that fail after it are no longer blamed on the card. A broken build environment used to be sent to a paid worker as a code fault; it now stops at the manager with one NeedFix. A refused automatic relaunch records its reason (NF-2026-03298)
- Lines added next to a line that the other side changed are merged by themselves. On real data 4 of 7 refused promotions and 10 of 11 conflicts in reworked files were of this kind and had to be merged by hand (NF-2026-03297)
- The short view of a returned card names the commands that returned it (NF-2026-03299)
- A test that is already red on the main branch is no longer blamed on the card. The comparison ran on the commit the worker had started from, now on the commit the card was checked against (NF-2026-03240)
- Automatic accept stops when the rework of a returned card changed or removed the assertions of the test that had returned it. Such a card had passed with a weakened test (NF-2026-03200)
- One refused write of the status file no longer ends a healthy worker run. On a stalled disk a single write outlasted the whole retry time (NF-2026-03294)
- A clock that steps back no longer puts the newest event archive before an older one, after which a finished run could read as still running (NF-2026-03295)
- An accept no longer runs all checks a second time because an unrelated uncommitted file appeared in the project meanwhile. In a hosted project that happened in 10 of 60 accepts and cost 8 to 20 minutes each time (NF-2026-03291)
- The accept's limited set of neighbour tests starts with the tests that name a changed function. The set was filled in alphabetical order, and one accept had left out all 11 test files that its change broke (NF-2026-03292)
- Finished worktrees are renamed aside at once and deleted in the background: deleting them was about 150 seconds of every accept on a slow disk (NF-2026-03290)
- A provider check of the dashboard on Windows no longer leaves its small output files behind: the next check removes what the previous one could not delete in time
- Before each validation command only the Python files of the tree are checked against the repository, not every file
- The storage cleanup reads the card table in 3 s of processor time instead of 17, after every task event
- An input that a failed validation run names and that git ignores is copied into the validation tree from then on, by itself or from the `include` list in `.aiworkhub/validation_inputs.json` (NF-2026-03289). A program that the build itself makes is never taken for such an input (NF-2026-03296)
- When the login of a provider has expired, a reviewer waits for the proven route instead of starting on one that had only failed there (NF-2026-03288)
- A manager correction may be up to 1 MiB, a refusal names the limit, and the reason of a blocked worker is kept up to 1000 characters and says when it was cut
- A worker creates a file in one edit call and changes several places of a file in one call (NF-2026-03272)
- Source Graph `mode=lines` reads several places in one call (NF-2026-03269) and works on a file the worker has edited or created (NF-2026-03267)
- A hand promotion can confirm a finding that its commit already fixed (NF-2026-03275)
- A hand promotion finishes a card that ended in a merge conflict, after its commands pass on the merged commit. The card could only be archived as not done, and the cards that depend on it stayed blocked (NF-2026-03285)
- The candidate tree view names the programs that run with low rights on the host (NF-2026-03276)
- Source Graph no longer leaves build files of a stopped refresh behind, and a complete answer no longer says it was truncated (NF-2026-03246)
- When a declared duplicate count grows, the message names the new pair first
- A read-only database is mapped into memory on Windows. One scan of a 1 GB task store made 141,229 read calls and now makes 9; the MCP server had been reading 80 MB a second in the background (NF-2026-03281)
- The review queue verifies only the reviews that are still open after each step instead of its whole history: up to 2.9 s of processor time became 10 ms
- Finding out which card a fix belongs to no longer walks the history of old cards commit by commit; the background scan had spent up to two minutes on it (NF-2026-03264)
- A busy database lock in the first phase of the background scan skips that phase only, not the whole scan (NF-2026-03265)
- A lock error that is over in milliseconds is retried instead of being reported as an unavailable task database (NF-2026-03253)
- The status of a card tells the truth: no findings count before a reviewer reported, no waiting review on a finished card, and no failure of an earlier attempt on a clean run (NF-2026-03255)
- A Source Graph search in ordinary words answers fast and lists source files before tests (NF-2026-03241)
- A worker's edit tool knows exactly which lines the worker has already read, so it neither skips unseen lines nor sends seen ones again (NF-2026-03268)
- A worker's prompt always contains the code its card names; older memory notes come only when the card asks for them (NF-2026-03261)
- A new card copies the scratch files its glob names and says which glob matched nothing, and `read_first` accepts a file that an earlier card will create (NF-2026-03252)
- The mailbox notice is added to a reply only when it changed or a callback waits, not to every reply (NF-2026-03273)
- The recipe hint looks at the command, not at the text of a script inside it, and names Source Graph when a script only reads code (NF-2026-03270)
- The git objects of a validation tree are kept apart and go away with the tree. They used to stay in the project's own `.git` for ever (NF-2026-03280)
- Worktrees of accepted, cancelled, failed and superseded requests are reclaimed by the ordinary repository cleanup; the cleanup used to be tried once at accept and never again. The newest attempt of an open card, a tree that a card names and a tree with a live process or reviewer stay (NF-2026-03278)
- A launch refused because the disk is nearly full now starts the repository cleanup once and says so together with the free bytes and the floor; the doctor reply carries a storage row with free space, worktree size and what can be reclaimed (NF-2026-03279)
- A replay that only re-validates unchanged code is no longer counted as the worker's failure (NF-2026-03260)
- A launch reply is a plain tool reply and not a background MCP task, so the manager is no longer woken a second time for a launch it has already read (NF-2026-03257)
- Of several cards waiting for the same work the oldest starts first, and waiting in the queue is no longer written down as a failed launch attempt (NF-2026-03277)
- Bytes that were copied into a worktree while they were uncommitted and were committed a moment later are no longer treated as dirty when the candidate is promoted (NF-2026-03274)
- A file that is newly listed in `deny_read` leaves every Source Graph reply at once, in every mode; the analytic and graph modes used to name it until the next refresh (NF-2026-03243)
- The search for stray crash dumps walks the repository at most once a day instead of on every cleanup pass; one walk took 54 seconds and deleted nothing (NF-2026-03282)
- Proof that a runtime is deployed reads the accepted receipts once per pass instead of once per task (NF-2026-03284)
- One place decides which card caused a bug, and it can also record that no card caused it (NF-2026-03263)
- The wake that announces a finished background accept is kept until the manager reads it; the queue clean-up used to delete it when it ran first, 72 of 296 in eight days (NF-2026-03287)
- A reviewer launch that failed before its provider started is repeated under the same card instead of leaving the review without a reviewer (NF-2026-03256)
- A Source Graph refresh publishes its database once instead of twice and rebuilds a bloated text index (NF-2026-03244)
- Source Graph replies to the manager leave out fields that only repeat the expected value (NF-2026-03271)
- A manual launch of a card that is already starting or running answers with that run instead of a refusal (NF-2026-03258)
- The scheduled compaction of old cards runs at most once a day instead of on every pass (NF-2026-03283)
- A card that has already waited once is not parked again behind a younger card (NF-2026-03286)
- After an update of AIWorkHub an accept no longer fails because an earlier version had checked the candidate: the check was repeated by itself, but the accept gave up instead of waiting for it, and the manager had to call it again
- The file list on the first page of a candidate's diff is six to fourteen times shorter: it repeated every symbol of a new file whose text follows anyway, and wrote each path twice. On three measured cards it took a third of the page and now takes 3 to 6 %, so the review gets nearly all changes with one call instead of two
- A provider that reached its limit gets work again only after it really served a launch. Three waiting cards had been started 132 times in three hours, each time to be refused (NF-2026-03249)
- After a session change the messages and the cards follow the manager that is alive now: a card launched again from a new session wakes that session, not the closed one (NF-2026-03254)
- Source Graph finds the module's own test in repositories with more than a thousand test paths (NF-2026-03242)
- A returned card may create a new file under a folder pattern it was allowed to write: the repeat was refused because the file did not exist at the start (NF-2026-03250)
- A card that could not be read while its result was being finalized says why, not only the kind of error
- The manager is no longer woken for a card while its automatic accept is still running: the message comes with the outcome. In one week 197 messages came too early, each one a turn in which nothing could be decided (NF-2026-03266)
- A card returned because it broke a declared rule says which rule, file and line. The message was the first 400 bytes of a report that lists the rules that passed first, so the worker saw none of the broken ones, and two different violations looked like the same failure twice and stopped the automatic return (NF-2026-03259)
- A NeedFix search that asks for archived records finds them: it searched only the active ones and said nothing about it (NF-2026-03262)
- A git file listing that fails while a worker folder is prepared is tried again, and if it still fails the card is reported as an environment fault instead of a fault of the candidate (NF-2026-03251)
- A project gets the current Claude hooks and settings when its manager session starts after an update. Until now they were refreshed only by the "Initialize" button, so projects kept running old copies and never got the hook that runs before a compaction. A project where nobody chose a compaction size also gets one that starts the summary earlier than the default (NF-2026-03225)
- A card whose automatic return was already planned is really returned when the process that should have done it dies: it stayed in review with nobody working on it (NF-2026-03233)
- A card no longer stops for good because a card it depends on is still in review: with red checks or a dead worker that card can still be repaired and accepted, so the dependent one waits and starts by itself. Only a finally failed or cancelled dependency blocks it; one hosted project had 25 such stops on 13 cards (NF-2026-03239)
- The short process list says why runs failed or are blocked: it counts the recorded reasons and names the newest five requests with theirs, where it said "8 blocked" and nothing more. A run keeps its failure reason after its worktree is removed (NF-2026-03238)
- The tool guard no longer refuses a search in a git-ignored folder on a busy computer: it gave git 2 seconds to answer, now 10
- A candidate's diff shows only what the candidate changed. Files that were already edited in the project when the worker started are no longer listed as its work: on a measured card 6 files instead of 14 and half the hunks. A file or folder named in the query limits the diff to it, and the next pages of a diff no longer parse every file again (0.6 s instead of 7 s) (NF-2026-03237)
- Finished cards older than the kept process history are archived again: they were refused forever because their process record was already deleted (NF-2026-03234)
- The bootstrap reply no longer says that the callback watcher command cannot be imported when it can (NF-2026-03235)
- An index that an earlier version wrote keeps answering after an update until it is rebuilt: every search was refused although the health check and the doctor said that all is well. The rebuild is requested by itself, a later version takes the writer over from an earlier one, and the doctor and the error text name the revision and the way out (NF-2026-03232)
- A window that waits while another one writes the index is no longer reported as stale: the launch check refused every launch there although the index was fresh and searches worked. A call from a script to a tool in another language no longer lowers the index quality either (NF-2026-03230)
- A click anywhere in a dashboard table row selects its task: a click beside the id highlighted the row while the details still said "No task selected" (NF-2026-03231)
- A card plan is no longer refused for text a check never runs: a `;`, `|`, `<` or `>` inside a quoted argument is plain text, objectives and list items may be longer, and `medium` and `feature` are understood (NF-2026-03229)
- A Python call or read through an imported module, a re-export, a relative import or a class in another file is linked to its definition; before, `impact` and `calls` missed most of those callers
- A name read without a call is linked too: an imported constant, a function passed as a value, a class in `except` or an annotation. Before, none of the 395 imported constants that product files use here had a reader, and a function that is only passed on was reported as unused
- An index updated in place equals one built from nothing: adding, moving or deleting a file links the files that import from it again
- Two AIWorkHub versions open on one repository no longer rebuild each other's index: the older one reads the newer index and updates only what changed
- A refresh that finds nothing changed no longer writes the index at all (NF-2026-03213)
- A refresh that changes a few files makes about a sixth of the disk writes it made before: the unfinished index copy no longer forces every step to disk, only the finished one is flushed
- An index refresh whose result could not be published because another program was reading the index keeps its prepared copy, so the next refresh stays small, and a reviewer's private index leaves no spare file behind
- An exited Windows process is never taken for a running one (NF-2026-03202)
- A renewed Claude login on the host reaches running workers (NF-2026-03205)
- The tree that proves a candidate is rebuilt when another accept changes one of its files during the build (NF-2026-03212)
- A card launched in parallel by explicit choice keeps that choice for its rework (NF-2026-03210)
- An automatic return names every red gate and does not reopen an inventory test (NF-2026-03201)
- An automatic return for a declared invariant names the breach instead of the first lines of the report
- Waiting for host validation is no longer recorded as a failed accept (NF-2026-03217)
- The janitor keeps the tree of a live candidate by name instead of reporting a failure (NF-2026-03220)
- A slow git call at the end of a worker run no longer makes AIWorkHub hash the whole tree: in one 1 GB project 285 of 761 runs lost up to six minutes each to it
- A build or test output that git ignores is no longer sealed into a candidate; an accept could refuse such a card after its whole validation
- A commit made while an accept prepares its combined tree no longer discards a tree that is still consistent
- A card that may write to `out/**` is no longer refused because the project's own build folder there holds more than 20 000 files
- A refused card that brings its own check command says what that card lacks
- The toolchain report names a registered folder that validation would skip; before, it said `ok`
- README: the proof list and the site carry dated lower bounds, and the `uvx` example runs the release wheel

## [0.13.57] - 2026-12-26

0.13.56 has a tag but no published release; its highlights are in its own section below.

### Highlights

- **A limit no longer stops Manager Chat.** When a session reaches its context, turn or money limit, also in the middle of a turn, the chat hands over to a fresh session that continues the work. A reached day limit is only a warning. Only your Stop ends the work.
- **An index refresh reads far less from the disk.** Each changed or removed file now touches only its own rows of the search table. Before, each one read the whole table: 218 GB in one measured refresh of a large repository.
- **Less repeated checking.** When another process has to finish a worker's result, it reuses the checks that already passed.

### Changed

- Manager Chat: every limit rotates the session, also inside a turn, and no limit refuses a message (NF-2026-03188)
- Manager Chat panel: a reached day limit is only a warning (NF-2026-03189)
- A finalization that is taken over reuses the validation rows that already passed (NF-2026-03187)

### Fixed

- Removing a file's rows from the index is a row lookup instead of a scan of the whole search table (NF-2026-03190)
- Tests that failed the 0.13.56 CI because of the Python version or the test order

## [0.13.56] - 2026-12-26

0.13.55 has a tag but no published release; its highlights are in its own section below.

### Highlights

- **Manager Chat can carry the whole manager role.** It shows what a turn, a session and a day cost, and stops at the money limits you set in the dashboard. Your messages and worker callbacks reach a turn that is already running. You can search in the chat, add a file or a selection with `@`, and click a file reference to open it at its line.
- **Manager sessions cost less.** A Claude session in Manager Chat starts with only the tools it may use, replies of the manager tools are shorter, and an automatic hook keeps the summary of a long session short.
- **Fewer stops during acceptance.** An automatic reviewer waits for a free worker slot instead of failing for good. Running accepts finish when the editor closes. Two additions at the end of the same file merge, also without a final newline. A check that was already red before a worker's change is not returned to that worker.
- **Less waiting.** Worker and accept trees copy only what differs, a check stage reserves only the cores it uses, cards that share only an ignored build folder run in parallel, and dependent cards no longer get stuck behind a finished or replaced card.
- **Read folders outside the repository.** Folders that a project's configuration names, such as a shared SDK, are readable inside the Windows sandbox without a change to the access rights on your disk.

### Added

- Manager Chat: what a turn, a session and a day cost, session and day money limits, and their settings in the dashboard (NF-2026-03154, NF-2026-03155, NF-2026-03156)
- Manager Chat: find in the chat, an `@` reference to a file or selection, and file references that open at their line (NF-2026-03162, NF-2026-03174)
- PreCompact hook: a short bounded compaction summary for a Claude manager seat (NF-2026-03175)

### Changed

- A Manager Chat session on Claude starts with only the tools it may use (NF-2026-03157)
- Owner messages and callbacks are delivered inside the running Manager Chat turn (NF-2026-03172)
- Worker and accept trees are prepared faster: only what differs is copied (NF-2026-03163)
- A worker tree is the same full tree the validation runs in (NF-2026-03159)
- A check stage reserves only the cores it really uses (NF-2026-03167)
- Cards that share only a git-ignored build directory launch in parallel (NF-2026-03161)
- Shorter replies of the manager tools (NF-2026-03176)
- Source text search can search a named excluded folder and says why a cursor is refused (NF-2026-03170)
- The release cut finds key-shaped strings in its first minute and reports why GitHub refused a push (NF-2026-03158)
- CI reports up to 50 failed tests of a run instead of stopping at the first

### Fixed

- Running accepts and reviewer preparation finish when the MCP server exits, instead of failing on a closed thread pool (NF-2026-03183)
- An automatic reviewer launch waits for a free worker slot instead of failing for good (NF-2026-03184)
- Two appends at the end of a file merge also without a final newline or beside a `=======` heading underline (NF-2026-03185)
- A gate test already red on the base commit is not returned to the worker as its fault (NF-2026-03160)
- Read roots outside the repository are readable in the Windows sandbox, without a change to the host's access rights (NF-2026-03164, NF-2026-03178)
- The first compile in a worker finds the project's own toolchain settings (NF-2026-03165)
- NeedFix convert keeps every task plan field (NF-2026-03166)
- Dependent cards no longer get stuck behind a finished or replaced card (NF-2026-03168)
- Four small manager refusals name the fix instead of blocking (NF-2026-03169)
- A background accept waits for its own host stage to finish (NF-2026-03171)
- An untouched but older check list in a card no longer raises the card's risk at the end of the review (NF-2026-03173)
- Accept no longer depends on a cleaned reviewer file (NF-2026-03179)
- A refused suite comparison records the result of the base run (NF-2026-03180)
- Rework recovery accepts what the real evidence writer records (NF-2026-03181)
- The first-contact report no longer hides a shared account name such as `runner` (NF-2026-03182)
- A scanner that holds a file for a moment no longer breaks the runtime cleanup on Windows
- An index refresh no longer fails, or runs twice, while another editor window reads its state file on Windows

## [0.13.55] - 2026-12-25

Versions 0.13.43–0.13.54 were local builds only and 0.13.42 has a tag but no published release; their changes
are released here. Each version keeps its full list in its own section below.

### Highlights since the last published release

- **A new dashboard view.** The **New view** button opens a modern layout at full window width and without pop-up windows; the transcript of the worker opens with the chosen task. The classic view stays the default, and nothing was removed from it.
- **The dashboard no longer freezes.** The storage scan that blocked it for 100–130 s at a time now runs separately. On large repositories usage, returns and statistics are filled in again.
- **Correct cost figures.** Model prices are current, one-hour cache writes have their own price, and sessions that used two models are priced.
- **More project types build and test inside the Windows sandbox.** Ninja and CTest builds, Node test runners that start child processes, and pytest itself now run there. Flutter and Dart checks, which the sandbox cannot run, go to the host lane instead of hanging. OpenCode and Kilo workers start on Windows again.
- **SDKs and dependency folders are configuration, not code.** A machine can register its toolchains once for all its repositories, and a repository can name the installed dependency folders (`node_modules`, `vendor` or its own) that its checks may read. The manager is asked to declare a project's SDKs when it sets the project up.
- **New repositories get useful first suggestions.** PHP, Dart/Flutter, .NET, Ruby and PlatformIO projects are recognized. Source files that are not UTF-8 are indexed and can be edited.
- **The first index of a large repository is much faster.** Measured: VS Code 1354 → 109 s, Airflow 825 → 154 s, gRPC 673 → 373 s.
- **Lower idle load and a smaller task database.** The background reconciler and the dashboard no longer redo unchanged work every few seconds: on our development machine this dropped from about 80% to 17% of one CPU core. A finished card stores a digest instead of its full file lists, and cleaning up a 1.29 GB task database takes 25 s instead of 148 s.
- **Simpler acceptance.** Neighbour tests now use one selection and one run. The background sweep, the test-impact map in the accept path and partial result reuse are gone: in our measurements they cost hours and almost never gave a usable result. A repository can choose to auto-accept clean high-risk candidates too.
- **Recorded lessons reach the workers.** Lessons and collected knowledge have their own space in the worker prompt, and a bad skill can be retired.
- **Release gate on foreign code.** Every release replays a small task on four pinned open-source projects: Airflow, gRPC, VS Code and LLVM.

## [0.13.54] - 2026-12-25

### Fixed

- The defect origin of a fixed bug is searched again while the accept commit is still being written; a missing commit is no longer stored as the final answer (NF-2026-03152)

### Changed

- Finished cards store a digest and an entry count instead of their full tree baseline maps, so the task database stops growing by hundreds of megabytes; the maps are read back from the request file (NF-2026-03151)
- The background cleanup of the task database reads the protected cards once per pass instead of once per batch: 25 s instead of 148 s on a 1.29 GB database (NF-2026-03153)

## [0.13.53] - 2026-12-25

### Fixed

- Manager-session cost is wrong: stale model prices, 1h cache writes priced as 5m, two-model sessions unpriced (NF-2026-03147)
- The base comparison judges a red neighbour test on a HEAD newer than the tree it failed in (NF-2026-03150)

### Changed

- Search replies repeat the query and path on every hit, and the size fit silently loses half of the hits (NF-2026-03146)
- The accept and reject tool schemas are 13-14 KB of prose each and are reloaded after every compaction (NF-2026-03148)

## [0.13.52] - 2026-12-25

### Fixed

- On a mature repository the full dashboard snapshot is over its byte bound, so usage, returns, runs, warnings and statistics are all empty (NF-2026-03144)

### Changed

- Modern dashboard view: replace the first layout with the polished one (panel on demand, compact overview, no cut columns or badges) (NF-2026-03142)
- Dashboard texts are hard to read: odd counters, ungrouped money, raw state words, raw JSON entries, accepted runs in warning colour (NF-2026-03143)
- Dashboard refresh reads every task row once per status and recounts unchanged decisions (NF-2026-03145)
- A manager is told to declare a project's SDKs when it sets the project up, with the file format in the message

## [0.13.51] - 2026-12-24

### Fixed

- A deleted path that has no bytes in the base counts as "reviewer could not inspect" and blocks the accept (NF-2026-03100)
- Dashboard freezes for 100-130 s every few minutes: the storage scan runs inline on the reader's only thread (NF-2026-03131)
- Host validation scratch trees are left in .aiworkhub/temp forever when one file cannot be deleted (NF-2026-03132)
- release_cut: a rerun deletes the previous attempt's test basetemp inside pytest startup, close to the 1200 s stall limit (NF-2026-03135)
- Accept starts serialized dependents before its own commit, so their worktrees are seeded from the old HEAD (NF-2026-03139)
- Accept refuses a sound candidate when an outside git diff cleared the sparse worktree's skip-worktree bits (NF-2026-03141)

### Changed

- Auto-accept clean high-risk candidates when the repository opts in; keep the bad-outcome brake (NF-2026-03128)
- Exchange server: show a small status preview of every connected hub (NF-2026-03129)
- Exchange server: per-version cost history on the problem page, short windows labelled insufficient (NF-2026-03130)
- Idle dashboard polls the MCP server about 50 times a minute and small reads queue behind the full snapshot (NF-2026-03133)
- Dashboard: add a modern view without pop-ups beside the current one (NF-2026-03134)
- release_cut: one untracked --allow-dirty document makes every retry run the whole host suite, and the 22+ minute first-contact replays repeat before each attempt (NF-2026-03138)
- Extension test gate stops at the first red file and runs one file at a time; a gate naming several files skips the flake check (NF-2026-03140)

## [0.13.50] - 2026-12-24

A local build. The highlights cover the changes since the last published release at that time; they are
released with 0.13.55.

### Highlights since the last published release

- **More project types build and test inside the Windows sandbox.** Ninja and CTest builds, Node test runners that start child processes, and pytest itself now run there. Flutter and Dart checks, which the sandbox cannot run, go to the host lane instead of hanging. OpenCode and Kilo workers start on Windows again.
- **SDKs and dependency folders are configuration, not code.** A machine can register its toolchains once for all its repositories, and a repository can name the installed dependency folders (`node_modules`, `vendor` or its own) that its checks may read.
- **New repositories get useful first suggestions.** PHP, Dart/Flutter, .NET, Ruby and PlatformIO projects are recognized. Source files that are not UTF-8 are indexed and can be edited.
- **The first index of a large repository is much faster.** Measured: VS Code 1354 → 109 s, Airflow 825 → 154 s, gRPC 673 → 373 s.
- **Lower idle load.** The background reconciler and the dashboard no longer redo unchanged work every few seconds. On our development machine this dropped from about 80% to 16% of one CPU core.
- **Simpler acceptance.** Neighbour tests now use one selection and one run. The background sweep, the test-impact map in the accept path and partial result reuse are gone: in our measurements they cost hours and almost never gave a usable result.
- **Recorded lessons reach the workers.** Lessons and collected knowledge have their own space in the worker prompt, and a bad skill can be retired.
- **Release gate on foreign code.** Every release replays a small task on four pinned open-source projects: Airflow, gRPC, VS Code and LLVM.

### Changed

- Remove the test impact map from the accept and finalization lanes: it selected nothing in 194 of 194 recent runs (NF-2026-03119)
- Neighbour tests: one simple selection, one run, and a base check with its own time budget (NF-2026-03120)
- Neighbour tests: delete partial reuse, red resume and correction reuse, keep exact green reuse (NF-2026-03124)
- Launch preflight reads the test files before it starts the probe for rows that would skip every test on this host.

### Fixed

- A reviewer launch that times out on an overloaded host reports the phase it was stuck in, not the timeout extension.
- Tool replies to a session without a verified Claude chat, such as the dashboard, no longer check the whole task store first: 4.7 s on the first reply with a 1.3 GB store, now 0.1 s.
- A host job that runs a stored recipe starts `python` with the repository's interpreter, not the first one on PATH. On Linux without a `python` command such a step could not start.

## [0.13.49] - 2026-12-24

### Fixed

- Worker regex code search never works on Windows: its matcher processes hang on the MCP request pipe (NF-2026-03122)

### Changed

- Remove the post-accept background neighbour sweep: hours per run, 57 of 65 red, almost never a usable cause (NF-2026-03118)
- Remove the function-level and native accept re-validation: a moved HEAD or a manager correction re-runs the declared rows (NF-2026-03121)

## [0.13.48] - 2026-12-24

### Fixed

- AppContainer SID is per repo and adapter, not per request: concurrent same-repo same-adapter workers can reach each other's worktrees (NF-2026-00041)
- Fresh current-head validation_replay template launches provider and cannot recover deterministic mode (NF-2026-00463)
- Cancellation loses initiator and exact mechanical cause across worker routes (NF-2026-00744)
- task_status returns not_found for the 8-character request-id prefix that every other reply displays (NF-2026-01000)
- AppContainer denies lstat on drive root D:\ to node realpathSync: crashes the OpenCode reviewer AND fails pytest neighbour rows that spawn node in the validation sandbox (NF-2026-01171)
- manager_correction cannot rescue a gate false positive: it validates, but the reviewer could_not_inspect blocker from the corrected gate stays (NF-2026-01189)
- GLM/vscode_lm reviewer can hang at request_accepted with no stall detection (NF-2026-02866)
- rework_no_delta deadlocks a card whose only red row is red on base: validation_only_replay is refused with predecessor_gate_missing (NF-2026-03000)
- Sparse validation tree lacks pyproject.toml, so the python-critical-lint gate runs ruff with no project config and fails every such card (NF-2026-03055)
- A platform skipif next to AppContainer env-skips makes a role row "unmeasured": routed_env_skip_explains requires every skipped test to be an environment skip (NF-2026-03056)
- Review chain reports manager_ready with fewer reviewer lenses than accept requires (tier medium at review_ready, high at accept) (NF-2026-03057)
- A manager-launched lens reviewer finishes without waking the manager; the target card waits up to 30 min in review (NF-2026-03058)
- Windows sandbox refuses every Ninja build although ninja runs there from a copy with a LOCAL pipe name (NF-2026-03064)
- ctest --test-dir and plain ctest get no build-dir write grant in the Windows sandbox and fail with rc 8 (NF-2026-03065)
- LLVM refusal is a false positive when an unstartable compiler is only first on PATH, and the restricted-token rung it falls back to never works (NF-2026-03066)
- Flutter and Dart validation rows hang in the Windows sandbox instead of being refused by name and sent to the host lane (NF-2026-03067)
- A Flutter/Dart card cannot be created with its checks only in host_commands, and its sandbox rows are not refused at create time on Windows (NF-2026-03068)
- Host-lane pytest failure reaches the rework worker without its cause: failed_tests is empty and only the last ~1 KB of output is kept (NF-2026-03071)
- Task templates always derive `node --test` for JS/TS tests, which fails in a jest, vitest or mocha repository (NF-2026-03075)
- Cold Source Graph merge commits (with fsync) once per file because `with conn` opens no transaction (NF-2026-03076)
- Recovery grants a validation-only replay for a worker_failed candidate that launch then always refuses, and the card is stranded in pending (NF-2026-03078)
- bodygrep over a sparse candidate/worker worktree answers "complete, 0 hits" while most of the repository was never opened (NF-2026-03080)
- A card that deletes files leaves both reviewers "could_not_inspect" even when they read every other changed file (NF-2026-03081)
- Reconciler idle CPU: accept receipts with optional fields are refused by the NeedFix store, so attribution retries the same ids every 30 s forever (NF-2026-03082)
- Worker supervisor started as a plain script cannot resolve relative imports: every Windows AppContainer launch dies at spawn on current main (NF-2026-03085)
- Worker-lane validation runs at a path so deep that Windows hangs in CreateProcess, and returns only after the client gave up (NF-2026-03086)
- Node test runners that start child processes hang in the Windows sandbox: run a LOCAL-pipe copy of node with a realpath fallback (NF-2026-03087)
- First-contact canary: the room's server has no manager identity and no task database, so --launch-card is refused before any worker (NF-2026-03090)
- Node validation rows fail in the Windows sandbox when a repository has no root package.json and an ancestor directory holds an unreadable one (NF-2026-03092)
- Brief task status drops a card's substatus, so a review_ready card reads as review with no substatus (NF-2026-03093)
- Registered toolchains reach only a validation row whose first word is that tool; python, cmake, ctest and npm rows that spawn it get no PATH, env or read grant, and Linux rows get none at all (NF-2026-03105)
- A source file that is not UTF-8 is invisible to the Source Graph: decode_error_fail_closed drops every symbol of a legacy-encoded PHP, C++, SQL or CMake file (NF-2026-03107)
- Semantic edit refuses every file that is not UTF-8, so a legacy-encoded source can be read but never changed (NF-2026-03108)
- OpenCode and Kilo workers die at start inside the AppContainer: Bun realpath walks to the refused drive root (NF-2026-03115)
- C++ indexing hangs on files with long comment blocks; other languages report the comment as the function's start line and signature (NF-2026-03116)

### Changed

- Reasoning outcome evidence excludes native CLI routes and currently has no matched effort cohort (NF-2026-00949)
- A read-only worker cannot run pytest (NF-2026-01203)
- Launch pre-claim still costs ~52 s per card on any project: toolchain_authority, workspace_creation, project_context and collision_guard recompute unchanged inputs on every launch (NF-2026-02603)
- A failed CI "Run Python tests" job does not name the failing test outside its raw log; release_ci_watch drafts a NeedFix with only the step name (NF-2026-02657)
- No test-impact selection for CMake/CTest repositories (non-pytest rows always run in full) (NF-2026-02797)
- Reviewer lenses of one candidate never share the prompt cache: each pays a full cold cache write (NF-2026-02816)
- Post-worker chain is serial: required reviewers start only after host validation, and accept re-runs the same tests on unchanged bytes (NF-2026-02833)
- No provider-free replay for an auto-rejected card whose candidate is sealed: only a paid relaunch is possible (NF-2026-03028)
- Host-stage result and row reuse does not see canonical changes to source a test imports (NF-2026-03059)
- Contained Windows worker has no way to run one build target or one test: validation_run accepts only the card's whole declared commands (NF-2026-03061)
- Concurrency risk signal is path-only, so most escalations to high touch no concurrency primitive (NF-2026-03062)
- No runner measures first contact with an unfamiliar repository; the pinned external corpus was never executed (NF-2026-03069)
- A bugfix Flutter/Dart card on a Windows host is refused: host_commands cannot carry validation roles (NF-2026-03072)
- A new repository gets no language match and no suggested check for PHP, Dart/Flutter, .NET, Ruby or PlatformIO (NF-2026-03073)
- First-contact canary stops before a worker runs: no accepted outcome, cost or route is measured on a foreign repository (NF-2026-03074)
- Cold index: cross-file resolution scans every module once per import (grpc 218 s, airflow 601 s, vscode 230 s) (NF-2026-03079)
- Reconciler idle CPU: every 30 s scan re-reads and re-hashes every review chain although no action is pending (NF-2026-03083)
- Dashboard idle CPU: each poll serializes the whole snapshot several times even when nothing changed (NF-2026-03084)
- Repositories with installed npm or Composer dependencies cannot run their own tests: expose node_modules/vendor read-only in every validation tree (NF-2026-03088)
- Source Graph per-file queries walk a whole-repository index because the database has no planner statistics (NF-2026-03089)
- Task creation refuses a card whose read_first is not exactly allowed_writes and does not say which list it expects (NF-2026-03091)
- A whole plan of task cards cannot be created in one call; the decomposition tool only previews and needs an existing code base (NF-2026-03096)
- Recorded lessons and collected knowledge never reach the worker's prompt: the development rules use up the context budget (NF-2026-03098)
- Automatic skill mining on every recorded lesson produces nameless repo-wide skills with harmful one-off rules (NF-2026-03099)
- A bad skill cannot be retired: the retirement report recommends it, but no manager tool performs it (NF-2026-03101)
- Report first-pass, review rounds and cost for cards whose worker got recorded lessons versus held-out cards (NF-2026-03102)
- Toolchain registry is per repository only: a machine's SDKs must be registered again in every repository, with hardcoded absolute paths (NF-2026-03104)
- Only node_modules and vendor reach a card's tree; a repository cannot name its own installed dependency directories (NF-2026-03106)
- An accept refused by a failed test does not say which test failed (NF-2026-03109)
- Held-out provenance ledger: a run JSON whose fitted and held-out data overlap must not pass the quality gate (NF-2026-03110)
- A red CI run on the pushed branch is invisible to the manager and has to be read by hand from the GitHub log (NF-2026-03111)
- The first-contact canary cannot be replayed from a stored artifact and no release runs it (NF-2026-03112)
- Remove the rework session-resume path: it never resumed a session once in 506 rework launches (NF-2026-03117)

## [0.13.47] - 2026-12-23

### Fixed

- A reviewer finding blocks acceptance and the worker required to fix it cannot read the finding (NF-2026-00338)
- VS Code LM semantic edit line-count authority disagrees on Unicode/control separators (NF-2026-00408)
- VS Code LM network transport failures are misclassified as candidate worker_failed (NF-2026-00427)
- Directory required-output finalization with recursive sealed manifests (NF-2026-00432)
- Repository Settings modal wastes viewport height and compresses model list (NF-2026-00518)
- Template immutable_inputs treats provenance markers as workspace paths (NF-2026-00529)
- Dead worker workspaces keep provider credentials — 323 auth files retained across live and quarantined worktrees (NF-2026-00576)
- Planned new output files are materialized as empty read_first inputs, making Source Graph-required tasks unwinnable (NF-2026-00647)
- Dashboard Live Output can pin a stale prior attempt during active rework (NF-2026-00734)
- Task validation may declare nonexistent package scripts (NF-2026-00735)
- Required-output mismatch suppresses validation and hides broken Python (NF-2026-00783)
- Validation contract rejects POSIX shell builtin `test` as a missing executable before provider launch (NF-2026-00850)
- Launch topic accepts hidden-invalid characters then fails to record its own mechanical blocker (NF-2026-00851)
- Retained candidate hash reopens a mutable path with unbounded read under DB writer lease (NF-2026-00943)
- LSP integration CI fails TS/JS enrichment on all supported Python versions (NF-2026-00952)
- Quality reviewer lane launches glm_5.3 without credentials (worker_failed, 0 tokens) (NF-2026-00974)
- Manager console send queue misbehaves: messages typed during a running turn are not reliably queued, ordered and delivered (NF-2026-00981)
- SDLC outcome metrics cannot locate bottlenecks: reviewer child tasks counted as cards, recent accepts unverified, attempt ledger scan hits its byte bound (NF-2026-00985)
- deny_read limits are checked only at launch, and amend cannot change deny_read, so the card is blocked forever (NF-2026-00998)
- Write lock held for 37 s makes a manager reject fail with write_lease_timeout (NF-2026-01005)
- Blind cards still receive injected project context; workers learned the scorer's admission rule from it (NF-2026-01010)
- deny_read glob under an in-repo symlink passes task create, then launch blocks deny_read_unenforceable_link (NF-2026-01072)
- Accept combined-tree extension-regression gate times out (300s) under concurrent worker load although every test passes (NF-2026-01077)
- contradictory_task_path_contract refuses a card when a forbidden path is only named in the objective text (NF-2026-02459)
- Reused NeedFix ids can be auto-resolved by historical Resolves: trailers from the pre-reset store (NF-2026-02463)
- Source Graph content caches trust a (mtime_ns, size) stat key: a same-size rewrite inside the mtime granularity serves stale text and can yield a complete false zero (NF-2026-02555)
- Callback watcher command is bound to one runtime generation: after a mid-session hot swap the manager had to rewrite the monitor path by hand (NF-2026-02592)
- Six-process write-lease test fails with WriteLeaseTimeout under host saturation and blocks unrelated cards as a finalization neighbour (write hold 3.4 s vs 120 ms nominal) (NF-2026-02609)
- accept_review keeps validating for minutes after a concurrent reject took the card, then fails with an empty reason (NF-2026-02634)
- The VS Code LM bridge refuses Source Graph mode "lines" that the MCP worker tool accepts (NF-2026-02646)
- A failed rework attempt deletes the previous candidate tree, so the last reviewable candidate is lost (NF-2026-02673)
- Worker can kill its own process tree with a broad `pkill -f` / `killall` / `taskkill /IM`; the worker shell guard should refuse pattern-based kills (NF-2026-02675)
- Finalization base-red check skips file-level collection errors (node_outside_selection), so a pre-existing red file fails every candidate (NF-2026-02729)
- Card creation accepts a role-bearing validation row whose tests all skip on this host; the behavioral gate then fails the candidate only after the paid worker run (NF-2026-02798)
- Repo-declared quality checks run candidate code unsandboxed on the host with write access to the shared toolchain and canonical runtime (NF-2026-02804)
- xdist worker start hangs in platform.platform() WMI query inside the Windows AppContainer validation lane (NF-2026-02808)
- Public repo: a downstream hosted project's name appears in tracked source comments and test fixtures (NF-2026-02813)
- Release cut does not freeze accept promotion: an accept that lands between the release commit and `git tag` ships under the tag untested by the cut and absent from its notes (NF-2026-02865)
- aiworkhub_agent_cancel_task returns [WinError 87] although the cancel took effect (NF-2026-02867)
- Reject relaunch at the depth cap leaves the capped successor unlaunched (NF-2026-02871)
- Accept refuses a stale-base candidate with PromotionVersionRegression although the candidate never changed the version line (NF-2026-02919)
- Reviewer submit: a corrected resubmission after a rejected finding is refused as quality_review_empty_after_rejected_intent, so the review never seals (NF-2026-02920)
- Validation lane at BELOW_NORMAL is starved ~57x by an external Normal-priority CPU job: rows take 50+ min and wall-clock tests fail spuriously (NF-2026-02931)
- Sparse worker tree misses files that validation tests open through path segments (path.join / spec_from_file_location) (NF-2026-02936)
- Validation-tree reclaim keeps a union tree with unknown or unparseable source forever (lost the old 24h fallback) (NF-2026-02955)
- Wave goals stay "open" and completion never resolves when goal tasks were accepted then archived or superseded by a finished successor (NF-2026-02957)
- Exchange client never moves a problem past "new": no pulled/converted/rejected status transitions (NF-2026-02958)
- Exchange sync runs once per MCP process and the bootstrap inbox reads the ambient repo root (NF-2026-02961)
- Dashboard freeze: every snapshot attempt rewrites three route records synchronously on the extension host (NF-2026-02962)
- Dashboard freeze: repository manifest and realpath re-resolved synchronously on every 400 ms manager-loop poll (NF-2026-02963)
- Dashboard freeze: system-log pipeline prunes 1200 entries per line and rewrites a 263 KB file synchronously every ~0.5 s (NF-2026-02964)
- Validation-only replay launch refuses on cache_identity drift instead of re-minting the toolchain receipt (NF-2026-02970)
- Accept neighbour selection missed a direct importer: 57bc99c6 landed with 12 red tests in test_process_launcher_appcontainer_spec.py (NF-2026-02971)
- Workers have no file-delete tool, so deletion refactors block with worker_blocker_reported:environment (NF-2026-02972)
- needfix_convert derives the card topic from a spaced or uppercase NF scope and fails with invalid_runner_or_topic (NF-2026-02973)
- Canonical base red: 31 tests in 15 files fail on main and hold auto-accept (NF-2026-02975)
- Accept neighbour selection omits a changed module's line-cap ratchet test, so a combined tree lands over the cap (NF-2026-02976)
- Janitor never releases union2 validation trees of accepted sources (source_not_terminal:accepted) (NF-2026-02977)
- Terminal log retention never prunes <rid>.worker-mcp.stderr.log, .cancel.json, .pre_provider_failure.json (NF-2026-02978)
- test_impact shards linger: session gw*.json never deleted after merge, request shards of decided tasks kept until the 64 cap (NF-2026-02979)
- Dashboard Live Output fails closed when the card lookup raises StorageNotReadyError (base-red since the current-request binding) (NF-2026-02980)
- Flaky extension test: system-log-prune-cost reads the log file before the debounced async write lands (NF-2026-02982)
- vscode_lm activity journal disables itself in the AppContainer validation lane: ancestor walk lstat/realpath of the drive root is EPERM (NF-2026-02983)
- stable-mcp-launcher hot-swap test f:drain reads one heartbeat at eof+15.5 s and goes red under load while the retired child is alive (NF-2026-02984)
- validation_failed packet lists failing: [] when only a blocking quality-gate check failed (NF-2026-02985)
- Auto-rework returns a correct candidate to its worker for an unrelated quality-gate flake; the worker then regresses correct code (NF-2026-02986)
- Node test scratch: mkdtemp under an existing node-test-scratch has no EPERM fallback (accept-time combined-tree validation fails intermittently) (NF-2026-02987)
- Pinned-base validation trees created with --no-checkout miss import dependencies outside allowed_writes/read_first (NF-2026-02988)
- Host env-skip stage fails a green routed command on pre-existing multi-line skipif marks and never runs the next routed command (NF-2026-02989)
- Background auto-rework relaunch and quality-reviewer launch blocked by dual_gate_closed: the process that runs them lacks AIWORKHUB_ALLOW_LAUNCH/ALLOW_WRITES (NF-2026-02990)
- Launch tests are not hermetic against the host's free disk: 24 neighbour tests go red when the tmp volume is under the 5% launch floor (NF-2026-02991)
- One wedged task-queue write-lease holder stops every MCP tool until the server restarts (NF-2026-02992)
- Claude manager callbacks wait for hours when its watcher is not running: wake_path_missing is visible only in health, never in the manager's own replies (NF-2026-02993)
- Detached accept shows no progress for 15-25 minutes: the job's stage and updated_at do not move while combined-tree validation runs (NF-2026-02994)
- Post-accept neighbour sweep holds auto-accept on stale or infrastructure failures (git timeout, 46-commit-old HEAD) that do not reproduce on canonical HEAD (NF-2026-02995)
- One provider 429 parks a working CLI lane for days: the quota park trusts a far reset time without probing the lane (NF-2026-02996)
- A Source Graph query with request_id writes spill files into the sealed candidate tree; the accept then refuses with scope_violation (NF-2026-02997)
- An accept that overlaps a running worker's allowed_writes does not notify that worker (NF-2026-02998)
- task_create accepts a read_first path that does not exist, and task_amend_pending cannot remove a read_first entry (NF-2026-02999)
- Reviewer submit is refused on a candidate that renames files (git mv): deleted paths carry sha null (NF-2026-03001)
- task_retry_terminal relaunch of a quality-reviewer card fails with quality_review_binding_required (NF-2026-03002)
- A required reviewer lost on MCP server restart is never relaunched; the card stays at required_reviewer_missing (NF-2026-03003)
- Context Graph read-only readers fail with OperationalError while a hot rollback journal is left by a crashed capture writer (NF-2026-03007)
- Context Graph stores a resumed/forked Claude session's copied history again under the new thread, so search returns every hit twice (NF-2026-03008)
- Accept-job heartbeat beat lost on Windows: host_validation_stage._write_json os.replace fails with PermissionError while a reader holds job.json (NF-2026-03009)
- Quality gate checks fail on Windows: the validation sandbox is launched with an empty worker identity (NF-2026-03010)
- Auto-rework treats a sandbox launcher refusal in a quality-gate check as a candidate defect (NF-2026-03011)
- Re-sent accept after a killed correction job does not restore the orphaned correction: scope_violation forever (NF-2026-03012)
- Post-accept neighbour sweep does not converge: 56 of 64 red, 1.2-8 h each, hold keeps auto-accept at zero (NF-2026-03013)
- test_test_impact_refresh_nf02560: 5 tests are red on a clean HEAD (shard plugin=no_report) (NF-2026-03017)
- Accept job restart re-runs a deterministic refusal and the earlier refusal reason is lost from the reply (NF-2026-03021)
- Validation-only replay ended finalize_failed:receipt_refresh_required and waited for a manual retry_finalization (NF-2026-03023)
- Deleted required output is counted as missing: an all-green candidate that deletes a file is auto-rejected (NF-2026-03024)
- A timed-out quality-gate command is classified candidate_code and auto-launches a paid provider rework (NF-2026-03025)
- Validation-only replay auto-recovery never fires: launch prefixes blocked_reason with claim_start_failed: (NF-2026-03026)
- Validation-only replay of a candidate that deletes a file is refused at claim (claim_binding_invalid) (NF-2026-03027)
- Host env-skip gate falsely fails a sound candidate: concatenated skipif reason is never exempt, and the persisted 1024-byte tail is re-scanned as unreadable (NF-2026-03030)
- Validation auto-rework leaves the card pending: its relaunch is orphaned and a second after_finalize records reject_failed (NF-2026-03031)
- Reviewer binding treats a deleted path (sealed hash None) as never inspected: every deletion candidate is reviewer_could_not_inspect (NF-2026-03032)
- Launch-serialization depends_on edge holds a card forever behind a blocker that stops writing without being accepted (NF-2026-03033)
- Janitor deletes a union validation tree while a finalization retry is building in it (stale liveness snapshot) (NF-2026-03034)
- Accept refuses a candidate whose required output is a sealed deletion (required_output_invalid:artifact_missing) (NF-2026-03035)
- Preflight spawn diagnostics cut the error code off when the path is long, failing extension tests in replay worktrees (NF-2026-03036)
- serialized_behind override parallel_overlap=true is refused as dependency_not_done once the serialized launch has added depends_on (NF-2026-03038)
- Operational auto-retry launched during a VS Code window reload fails on Claude auth refresh and leaves the card blocked (NF-2026-03039)
- Windows fchmod skip in test_worker_workspace.py claims a sandbox cause, so every host-lane run of the file fails (NF-2026-03040)
- Exclusive benchmark resource class is unreachable from a card and invisible while it holds the slots (NF-2026-03041)
- Auto-accept lane ignores the card's declared high risk tier (NF-2026-03042)
- quality-gate-regression intermittently hangs after pytest reaches 100% in the validation sandbox (NF-2026-03043)
- Recipe runner Windows env drops PROGRAMDATA, so every Win32-OpenSSH recipe (ssh/scp) exits 255 (NF-2026-03044)
- Windows claude_cli workers cannot read card read_roots: every read-only verification card fed that way produced nothing (NF-2026-03047)
- Read-only workers cannot file a blocker report, so unreadable input ends review_ready with an empty result (NF-2026-03048)
- Dependency autolaunch does not start a serialized_behind card after its dependency is accepted (NF-2026-03049)
- AppContainer lane: a denied temp directory loops tempfile forever; sandboxed pytest hangs at session finish (NF-2026-03050)
- project_context.blind is enforced but cannot be set through any MCP task surface (NF-2026-03051)
- Accept refuses post_promotion_candidate_mismatch when sealed changed paths include a no-op path (NF-2026-03052)
- release_cut: an accept landing between host_tests and the release commit still ships untested bytes (NF-2026-03054)

### Changed

- Context cache is dormant and does not reduce project-context construction cost (NF-2026-00406)
- P4: One protocol-alert schema and atomic writer (NF-2026-00682)
- P5: One canonical JSON output implementation for manager and worker (NF-2026-00683)
- The first validation-only replay launch after recover_blocked_rework fails with validation_toolchain_authority_receipt_card_identity_mismatch; a second recover+launch succeeds (NF-2026-01047)
- No per-MCP-tool call meter: manager tool-surface reduction cannot be measured (NF-2026-01074)
- review_packet omits the result of a read-only (research) card (NF-2026-01200)
- Idle AIWorkHub MCP servers burn CPU and memory: 76% CPU / 2.6 GB and 39% / 360 MB, dashboard_reader 17% / 140 MB (NF-2026-02455)
- Refusals that do not teach: session_write, callback_ack and needfix_transition errors omit the valid arguments, actions or reason (NF-2026-02460)
- Reviewers do not receive the card's read_first files and flag code a cited domain rule mandates (NF-2026-02461)
- A task_created NeedFix whose unlaunched card is already covered by a landed fix has no direct close path: duplicate and resolve_verified both refuse task_created (NF-2026-02600)
- vscode_lm_activity redactor has no PEM private-key rule and leaves part of a quoted secret that contains a backslash-newline (NF-2026-02644)
- Exchange hub: problem detail page/API, evidence-based closure rule and "fixed in a newer version" view (NF-2026-02959)
- Exchange hub hardening: connection cap, schema user_version migrations, paginated problem list (NF-2026-02960)
- Dashboard reader: single-threaded snapshot build blocks small requests (p90 11 s, max 137 s) and three reader processes run at once (NF-2026-02965)
- Dashboard freeze: every snapshot is re-sanitized and all ~20 panels re-rendered even when nothing changed (NF-2026-02966)
- Dashboard refactor C1: tests read extension.js/app.js/app.css source text directly, so any module move breaks them (NF-2026-02967)
- Dashboard refactor C2: dead code in the extension (DashboardViewProvider, sidebar branch, runtime-events.js) (NF-2026-02968)
- Declared validation fails on the base commit: node vscode-extension/test/run-all.js [cmd 8c47f8e92e97] (NF-2026-02969)
- Declared validation fails on the base commit: .venv/Scripts/python.exe -m pytest tests/test_dashboard_mcp_app.py -q [cmd 679bc1edebcc] (NF-2026-02974)
- Fixed 300/600 s reviewer and validation timeouts kill work under IO load; they are not load-aware and not a dashboard setting (NF-2026-03005)
- bodygrep over a large folder returns result_state incomplete after one page; callers stop instead of following next_cursor (NF-2026-03006)
- Accept spends 42% of its time unattributed and repeats declared validation without accept slot priority (NF-2026-03014)
- Launch and validation run on an installed runtime that lags canonical, and nothing tells the manager (NF-2026-03015)
- Owner switch: turn all neighbour-test stages off for this repository (temporary, until the neighbour refactor) (NF-2026-03016)
- Launch must serialize cards whose source write scopes overlap (auto depends_on, explicit override) (NF-2026-03019)
- Accept: check parent_changed_since_launch before the combined-tree validation, not after it (NF-2026-03020)
- Exclusive "benchmark" resource class so timing runs do not share the CPU with accept validations and worker builds (NF-2026-03022)
- Bootstrap mailbox.loop tells a Claude manager to start a watcher even when the Stop hook already arms the wake (NF-2026-03029)

## [0.13.46] - 2026-12-22

### Fixed

- Validation can exhaust host memory; a worker died with exit -9 (OOM kill) (NF-2026-01003)
- Context Graph redaction rewrites ordinary prose: "Basic auth" becomes "Bearer [redacted]", and token:/prompt: assignments are redacted across newlines (NF-2026-02889)
- Compaction brief never finds the Claude CLI manager's handoff; WorkHub should build the session ledger mechanically (NF-2026-02893)
- session_current_state reports stale state as "current": global last_write_at and topic-only match (NF-2026-02894)
- Stale accept jobs are never reaped; brief and accept_job disagree on what is in flight (NF-2026-02895)
- Terminal orphan QUALITY_REVIEW cards are never archived and fill the compaction brief (NF-2026-02896)
- WSL release suite starts a real Claude Code session through WSL interop ("models") on every release cut (NF-2026-02900)
- Workforce catalog shows zero outcome history for every worker, so routing ranks on the prior and falls to the lexical tie-break (NF-2026-02901)
- MCP server deadlocks at startup: the shared deferred-module lock inverts against Python's import locks, and every later tool call hangs (NF-2026-02909)

### Changed

- No manager-approved host-side validation for hardware/Docker projects; host_commands do not count in the validation gate (NF-2026-01018)
- Auto-launched quality reviewer sometimes runs on haiku (NF-2026-01202)
- Neighbour test selection is Python-only: hosted non-Python projects get no test-impact map and no digest-keyed reuse (NF-2026-02584)
- Reviewer quality eval with seeded-defect fixtures (NF-2026-02759)
- Context Graph search, range and related return unbounded full event content: no excerpt, no byte cap, no role/type/time filters (NF-2026-02890)
- Context Graph never links ids mentioned in content (NF/RM/task/commit) and chat events never get a task_id, so a card's discussion is unreachable by relation (NF-2026-02892)
- Truth gate: the hub never checks its own reported state against the canonical store, so drift stays silent for days (NF-2026-02902)
- Linux-only test failures surface only at the release cut: accepted cards are never replayed on POSIX (NF-2026-02904)
- Claude manager route has no guaranteed event wake: review_ready cards waited ~3 h on a passive mailbox (delivery_mode poll, watcher_lease_absent) with no owner escalation (NF-2026-02905)
- No content-addressed store for large untracked artifacts (models, caches, datasets): workers, scratch trees and host jobs cannot mount them read-only by digest (NF-2026-02906)
- No manager tool enables a provider/model in the repository model policy: workforce_upsert(enabled) succeeds but the worker is not launchable and reroute answers workforce_route_unavailable (NF-2026-02908)
- core.py has 18 lines of ratchet headroom: move the NeedFix block into core_needfix (NF-2026-02911)

## [0.13.42] - 2026-12-20

Versions 0.13.39, 0.13.40 and 0.13.41 were local builds only; their changes are released here.

### Added

- Host jobs survive a restart: a read-only host job list tool, and the server resumes a lost job at startup from its first unfinished step (NF-2026-02832).
- Detached accept jobs can be read by request or task alone and restarted by job id from the parameters stored with the job (NF-2026-02818, NF-2026-02827).
- Release notes are drafted from accepted commits' `Resolves:` trailers and NeedFix titles (`release_metadata.py draft-notes`) (NF-2026-02824).
- The private-name guard also scans what a release adds to tracked files and commit messages, not only the tracked stores (NF-2026-02823).
- A manager tool builds a hash-verified `manager_correction` patch from line edits of the sealed candidate (NF-2026-02819).
- Repository policy `low_confirmed_is_debt`: a confirmed LOW finding can be recorded as debt instead of sending the card back (NF-2026-02834).
- Detached accept jobs killed by a server restart are restarted on the next manager bootstrap (NF-2026-02831).
- After an MCP server restart, dead required reviewers are relaunched once, lost pre-review workers are retried once, and bootstrap reports whether a window reload is safe (NF-2026-02859).
- Repository-registered SQLite tools in `tools/`: `sqlite_index_audit` lists duplicate and prefix-redundant indexes, and `sqlite_explain` shows a read-only query plan (NF-2026-02874).
- A review-and-accept lifecycle guide (`docs/REVIEW_AND_ACCEPT.md`), linked from the README and the Pages site.
- Init Repo installs the universal tool recipes and the project's own `tools/` recipes, and the manager bootstrap seeds the full catalogue on a background thread once per catalogue or `tools/` change; a host whose toolchain cannot be measured is retried, not recorded (NF-2026-02873).

### Changed

- Neighbour tests: a per-test input-digest green cache skips a test whose inputs did not change, accept neighbour sets include repo-wide guard tests, and `accept_neighbour_tests.py` is split into selection, evidence and runner modules (NF-2026-02758, NF-2026-02784, NF-2026-02787, NF-2026-02756).
- Repo-declared quality checks reuse their result while the digest of their inputs matches, and hold a host slot while they run (NF-2026-02794).
- Accept carries declared validation rows over when none of their inputs changed since finalization, also across a correction plus canonical drift; detached accept jobs wait for the promotion lock instead of discarding their validation; and more of the accept wall time is attributed to named phases (NF-2026-02826, NF-2026-02825, NF-2026-02815).
- A red declared or neighbour row at finalize reruns only its failing nodes in isolation to tell a host-load flake from a real failure, and the post-accept neighbour sweep isolates named serial failures and records their text before it holds auto-accept (NF-2026-02718, NF-2026-02805).
- Callback wait and the wake peek hold review members whose reviewer chain is still live, so a wake carries actionable work (NF-2026-02820).
- Finding disposition takes a batch, and an accept with a `manager_correction` confirms the findings it names (NF-2026-02821).
- The compaction brief carries live manager state, and the Context Graph records follow-up use (NF-2026-02822).
- `needfix_convert` derives topic, required outputs and validation roles, and card create finds files that pin the digest of a file in `allowed_writes` (NF-2026-02817, NF-2026-02837).
- Test selection follows data files: a changed data file selects the tests that open it (NF-2026-02839).
- A clean accept defaults its learning disposition, review and accept replies drop bytes the manager never reads, a small hot set of MCP tools loads without a ToolSearch round trip, and a zero-hit literal bodygrep query that looks like a regex gets a `re:` hint (NF-2026-01114, NF-2026-02664, NF-2026-02814, NF-2026-02836).
- Process event history is bounded instead of growing without limit (NF-2026-02791).
- The workforce catalog, rank and reroute share one route-eligibility predicate (NF-2026-01185).
- The launch lock covers only the atomic admission decision; worktree provisioning runs outside it, so parallel launches no longer queue behind each other (NF-2026-02861).
- Host jobs wait for resources by a progress-based, configurable deadline, and `host_job_status` defaults to `detail=brief` (NF-2026-02857, NF-2026-02844).
- Workforce: `codex_cli` catalog rows come from the authenticated codex model list, and rank excludes a route whose adapter capability is unknown (NF-2026-02829, NF-2026-02830).
- Auto-rework records why it did or did not relaunch, and a review-complete wake names the target card when its last required reviewer finishes (NF-2026-02835, NF-2026-02858).
- The manager router is listed, so callable-only manager tools are reachable (NF-2026-02842).
- Task store indexes: per-task callback outbox lookups and the earned-autonomy history read use indexes instead of a full scan, the duplicate callback state indexes are dropped, and indexes a release adds are installed on an existing store at its first writable open instead of only at Initialize (NF-2026-02872, NF-2026-02885).

### Fixed

- Detached accept jobs wait out `host_validation_pending` like the auto-accept lane, the validating reply names the accept phase and its ages, and a raised job carries the message, a traceback tail, the job log and whether a retry is safe (NF-2026-02792, NF-2026-02795, NF-2026-02801).
- An accept with a `manager_correction` killed by a server restart no longer quarantines the card: an on-disk correction journal restores the retained worktree, and recover names the specific refusal (NF-2026-02799).
- A correction-accepted `validation_failed` card counts as done for its dependants and renders as accepted (NF-2026-02800).
- Reviewers: the reason a `validation_failed` candidate is not auto-reviewed reaches the manager, a reviewer's Source Graph prewarm is judged by its heartbeat instead of a 300 s wall clock, and lane fallback skips lanes whose provider recently failed authentication (NF-2026-02802, NF-2026-02851, NF-2026-02855).
- `task_amend_pending(cancel_live_launch=true)` keeps a `validation_failed` request's sealed delta, and a manager validation amend replays the sealed bytes instead of minting `rework_no_delta` (NF-2026-02807, NF-2026-02812).
- Registered toolchain roots precede the ambient PATH in validation rows, and worker sandbox validation reads the canonical toolchain registry (NF-2026-02811, NF-2026-02847).
- Manager-ready publish authenticates one review chain at a time and never under the task-store write lease (NF-2026-02849).
- A starting reservation whose owner process died is retired as `orphaned_reservation` before it expires (NF-2026-02594).
- Sandbox-hint skips without a marker, in test files the candidate changed, are routed to the host (NF-2026-02630).
- The Source Graph candidate overlay serves `validation_failed` candidates (NF-2026-02773).
- A card parked in `quota_wait` can be rerouted in place to another lane, and a host-job completion callback is deduped against its card's own callbacks and dropped once the card is finished (NF-2026-02789, NF-2026-02790).
- A host job's relative `argv[0]` resolves against the step cwd inside the job tree (NF-2026-02809).
- The post-accept sweep lock is reclaimed from a dead owner, and its refusals name their kind (NF-2026-02788).
- The worker validation toolchain memo is keyed on the content of `toolchains.json` (NF-2026-02781).
- Canonical-head test regressions after accepts are repaired (NF-2026-02810, NF-2026-02853, NF-2026-02876, NF-2026-02877, NF-2026-02878, NF-2026-02879, NF-2026-02880).
- `release_cut`: an untracked `--allow-dirty` path no longer voids the test-impact resume, and a release whose version equals the local-VSIX working version is refused (NF-2026-02785, NF-2026-02783).
- A promotion merge keeps both sides when two accepted candidates only insert lines at the same place (NF-2026-02838).
- `validation_only_replay` binds to the latest `review_ready` candidate, and the reject-review automatic replay and the resource-queue poll survive a transient write-lease timeout (NF-2026-02843, NF-2026-02848, NF-2026-02862).
- A detached accept of a high-tier candidate without `confirm_high_risk` is refused at once instead of after validation (NF-2026-02852).
- The post-accept sweep names the accept's own commit as `caused_by`, and a finding dismissal never blocks for the full probe deadline (NF-2026-02854, NF-2026-02856).
- The Windows AppContainer lane refuses before spawn when the codex home is unreachable (NF-2026-02828).
- An expired starting reservation without a process id on an already decided card is retired instead of blocking its reviewer slot (NF-2026-02850).
- Reviewer launch accepts the `worker_id` spelling of a runner and folds it to the execution runner (NF-2026-02875).
- OpenCode Go is no longer capped at one running process by default; `AIWORKHUB_PROVIDER_LAUNCH_LIMITS` is the only source of a per-provider cap (NF-2026-02882).
- A recipe's optional text parameter may be empty: an empty value is accepted, and an omitted optional text slot renders as an empty argument; a required one still refuses it (NF-2026-02883).
- The dashboard snapshot memo is keyed on content marks of the task, NeedFix, roadmap and skill stores instead of file timestamps, so bookkeeping-only writes no longer force a rebuild every few seconds (NF-2026-02886).
- A reviewer parked in `quota_wait` is relaunched when its quota resets, also when the quality-review orchestrator owns it (NF-2026-02884).

## [0.13.38] - 2026-12-17

Version 0.13.37 was a local build only; its changes are released here.

### Added

- Earned autonomy for the auto-accept lane: a per-class streak of clean accepts widens or narrows which candidates the lane may accept without the manager (NF-2026-02751).
- A recent-accept clobber detector flags a candidate that removes lines that recently accepted cards introduced (NF-2026-02752).
- Reviewer evaluation from history: recorded-findings recall and noise, then lens replay on historic cases with a chance margin, a held-out split and a keep / not-yet / take-back verdict (NF-2026-02714, NF-2026-02715).
- Workforce routing gives under-sampled runners a deterministic exploration share of low and medium cards (NF-2026-02753).
- Task create appends a pytest row for every required test output that no validation row runs, and warns when a forbidden pattern overlaps a declared read-only input (NF-2026-02780, NF-2026-02764).
- Inventory guards that scan a tree run at the accept contract tier whenever a file under their scanned root changes; hosted repositories can declare their own (NF-2026-02698).

### Changed

- `accept_review` returns at once and delivers its outcome by callback instead of holding the manager's tool call for the whole validation (NF-2026-02739).
- The accept neighbour stage is bounded: at most 12 neighbour test files per development card with the overflow sent to the post-accept sweep, one wall-clock budget with an environment-failure fast fail, no recorder double run or long serial rerun, capped flaky and base-red reruns, finalization results reused at every risk tier and after a manager correction, and the heavy slot released while the base tree builds (NF-2026-02734, NF-2026-02757, NF-2026-02740, NF-2026-02717).
- A changed module's size-ratchet test is always in its accept neighbour set; a test that only names the module's path is ranked, not pinned (NF-2026-02777).
- The test-impact map engages at accept when a recorded dependency moved and survives a global-invalidator commit, so accepts stop falling back to the whole-file lane (NF-2026-02707, NF-2026-02742).
- The post-accept neighbour sweep runs in the lowest host priority class, below finalization (NF-2026-02754).
- Idle cost: process-event ledger readers and the review drain replay appends instead of re-reading the whole ledger and every rotated archive, archives have retention, and the dashboard snapshot keys its history on the database WAL stamp and resolves the repository root once per refresh (NF-2026-02700, NF-2026-02736, NF-2026-02748, NF-2026-02749, NF-2026-02737, NF-2026-02775).
- MCP `tasks/get` is a cheap state-only poll with a measured poll interval, and `needfix_convert` with `launch=true` runs as an MCP task (NF-2026-02701).
- Generated agent instructions have one universal core for every repository; the per-seat managed block makes CLAUDE.md manager-only, drops duplicate Source Graph rules and removes legacy sections on upgrade (NF-2026-02732, NF-2026-02738).
- The Stop hook arms the callback wake itself, and deciding a card settles its leased callback batch, so the manager neither starts a watcher nor acks by hand (NF-2026-02706, NF-2026-02703).
- Compaction rehydrate injects only this session's fresh handoff, size-capped (NF-2026-02730).
- `worker_workspace.py` is back under its 13,000-line ratchet (NF-2026-02776).

### Fixed

- Reviewers: required lenses launch and retry without the manager, preparation has a progress-gated deadline with a named timeout site, a blocked or failed reviewer releases its launch slot at once, an auto reviewer blocked by infrastructure is relaunched once on the next lane, and a repeat finalization no longer strands a request in review (NF-2026-02676, NF-2026-02709, NF-2026-02710, NF-2026-02712, NF-2026-02735).
- Rework: base-drift conflicts reach the worker prompt and survive a terminal retry, an add/add path becomes a conflict notice instead of a refusal, the review packet separates the worker's change from base movement, and `recover_blocked_rework` derives the clean root itself (NF-2026-02723, NF-2026-02721, NF-2026-02720, NF-2026-02704).
- Launch: the request id is reserved durably and returned before provisioning, expired never-launched reservations are terminalized, and overflow module names already granted to another live card are skipped (NF-2026-02711, NF-2026-02719, NF-2026-02722).
- Storage: orphaned, stranded and long-blocked worker trees and stale Source Graph base pins are reclaimed, review quarantine of closed cards expires, and launch refuses on a nearly full disk (NF-2026-02725, NF-2026-02726, NF-2026-02727).
- Validation trees: canonical git state is kept, the untracked canonical delta is overlaid byte for byte, materialize and `allowed_writes` globs seed only tracked files, and the candidate manifest is the net base-to-candidate diff (NF-2026-02708, NF-2026-02772, NF-2026-02763, NF-2026-02769, NF-2026-02731).
- Windows AppContainer: the adapter's own temp and state directories are granted, a `ctest --preset` row gets its build-dir grant, exit-preflight lint runs through the contained lane, and the git-cwd skip recognizes git's error inside wrapped exceptions (NF-2026-02768, NF-2026-02770, NF-2026-02782, NF-2026-02746).
- Workers: Source Graph answers for files the worker created or changed, `validation_run` applies the toolchain `path_prepend`, and semantic edit writes a literal backslash-u sequence byte for byte (NF-2026-02713, NF-2026-02767, NF-2026-02771).
- Tool guard: an excluded name reached through a symlink is judged on the unresolved path, and the bounded Read has a ceiling and is allowed for every Source Graph exclusion kind (NF-2026-02741, NF-2026-02733).
- Dashboard: the Outcomes row counts cards, labels Finished clearly and shows unknown usage as unknown, and "! Route" no longer shows for a live Claude manager (NF-2026-02724, NF-2026-02774).
- The dependency gate and `task_list` agree on a satisfied dependency, `callback_wait` no longer reports a finished worker as lost, the host stage result carries a schema version, an environment-skipped conftest change reaches the host stage, Source Graph diff answers accepted and unknown requests correctly, and infra-blocked signatures strip UUID paths whole (NF-2026-02765, NF-2026-02750, NF-2026-02766, NF-2026-02747, NF-2026-02705, NF-2026-02743, NF-2026-02745).
- The extension finds or provisions Python itself; runtime repair no longer falls back to a missing `py` launcher (NF-2026-02716).
- The test suite scrubs inherited `GIT_DIR` and related variables so a fixture can never turn the canonical repository bare, and canonical main is green again (NF-2026-02744, NF-2026-02728).

## [0.13.36] - 2026-12-15

### Added

- Launch phase timings record the launching thread's CPU time beside the wall time of each phase, so a phase that waits on a lock, the GIL or IO is told apart from one that computes (NF-2026-02696).
- A card whose write target sits near the module-size ceiling gets a fresh sibling module destination at create time, sealed into the launch and named by the exit preflight, so the worker extracts code instead of stalling on the ratchet (NF-2026-02683).

### Changed

- The worker exit preflight rehearses `ruff`, `git diff --check` and the OS-dependency boundary ratchet on the changed files before the worker exits, instead of the finalizer refusing them afterwards (NF-2026-02684, NF-2026-02689).
- A neighbour test outside `allowed_writes` that is green on base is amended into the card once instead of waking the manager; repository guard tests and more than three paths still go to the manager (NF-2026-02682).
- The accept neighbour set always runs the primary test file of each changed module (NF-2026-02695).
- Test-impact selection: accept uses the test-impact lane again, after it had been handed the sparse worker worktree as its root and fell back to file selection on 28 of 28 measured accepts (NF-2026-02662); one unsettled walk in a single test file no longer sends every change to the full suite (NF-2026-02690); conftest fan-out follows import-time edges only, so a function-local conftest import no longer selects every test (NF-2026-02691).

### Fixed

- Idle MCP server CPU: the storage janitor's base-pin reclaim rebuilt the sealed reviewer-attempt index for every terminal request and re-read the process ledger each time. It now builds the index once per sweep; on a repository with about 6,000 finished requests one sweep fell from an estimated 730 CPU-seconds to about 0.2 s (NF-2026-02697).
- Failing pytest ids are read from the full-stream digest, not only the truncated output tail: the validation-failed packet names every failing test (NF-2026-02694), and a base-red row is classified `environment_blocked` instead of being auto-reworked (NF-2026-02693).
- A correct candidate whose tests write to `/tmp` (the `tempfile` default) no longer turns red in the Linux validation sandbox, which had mounted `/tmp` read-only (NF-2026-02672).
- The finalization neighbour zero-collection retry also fires for AppContainer-lane rows (NF-2026-02692).
- The post-accept sweep hold is reported as an auto-accept-only hold, not as an accept blocker (NF-2026-02686).
- A reject during reviewer prewarm supersedes the reviewer: the target is re-checked after the prewarm slot wait and on prewarm failure (NF-2026-02688).
- Every fd readiness wait goes through one `selectors`-based helper, so none hits the `select.select` fd ceiling (NF-2026-02687).
- Hub mail discovery retries a transient socket or select failure until its deadline instead of ending early (NF-2026-02685).
- Unit tests never reach the live `gh` CLI: one autouse stub in `tests/conftest.py` covers them all (NF-2026-02656).

## [0.13.35] - 2026-12-14

### Added

- Native builds in the Windows AppContainer sandbox are measured end to end: a real-spawn canary configures, builds and tests a C/C++ project with CMake and builds a C# project offline with dotnet, and every grant or environment gap it found is fixed. The toolchain install root gets a read-and-execute grant chosen only from the row's own arguments, the host environment, or a PATH lookup that resolves to the same file, never from a file the sandbox can write. A row whose LLVM driver cannot start inside the container is refused by name before launch instead of failing late (NF-2026-02670).

### Changed

- Accept holds less and waits less: the server accept lock covers only promotion, so accepts of different cards validate at the same time (NF-2026-02661); the cheap merged-tree static checks run before the host stage and the neighbour tests (NF-2026-02642); the accept-lock wait is bounded (NF-2026-02658, NF-2026-02659).
- Neighbour-test selection at accept also picks repository rule tests, tests that name a changed path, symbol or diagnostic, and tests that monkeypatch a changed symbol (NF-2026-02645).
- A high-risk accept reuses the neighbour verdicts of tests whose inputs did not change and records why each other test re-ran. A test that patches the candidate by a dotted name re-runs when a module the candidate imports changed, and re-runs when that cannot be resolved (NF-2026-02667).
- `core.py`, `source_graph.py`, `worker_workspace.py` and `process_launcher.py` are back under their line ratchet (NF-2026-02650, NF-2026-02651, NF-2026-02649, NF-2026-02626).

### Fixed

- `accept_preview` and `accept_review` derive the effective risk tier through one function, protected paths included, so they no longer disagree (NF-2026-02641).
- The host stage outlives the MCP process that started it, and a stage that never completes is refused by name instead of staying pending (NF-2026-02666); an amended path outside a sparse candidate is anchored on the stage tree (NF-2026-02663).
- The post-accept neighbour sweep names its failures from a structured result and re-runs a red test once before it holds auto-accept (NF-2026-02643). A red it cannot parse re-runs once in isolation, its output tail is kept, and the hold names the cause, the failing tests and the log (NF-2026-02668).
- A validation-only replay of identical bytes counts as the same candidate (NF-2026-02665).
- The stall watchdog credits CPU-only progress without output only up to a bounded silence (NF-2026-02660).
- A reviewer that failed to launch no longer holds its lens or a process slot (NF-2026-02640).
- Files changed in a worker worktree after the worker exited count as infrastructure, not as the worker's scope violation, and the review workspace survives a scope reject (NF-2026-02625).
- A rework resume falls back to a fresh run when the provider transcript is gone (NF-2026-02671).
- The tool-guard hook judges Grep and Glob by path, and the installer drops the path-blind raw-discovery deny when the hook is installed (NF-2026-02669).
- `manager_candidate_tree` falls back to the retained worker worktree when no host-stage tree exists (NF-2026-02545).

## [0.13.34] - 2026-12-13

0.13.33 was tagged but never published: CI failed on its tagged commit, and the Release workflow only publishes a commit whose CI run passed. This release ships everything listed under 0.13.33 below.

### Added

- `aiworkhub_worker_blocker_report`: a worker that finds its card, write scope or environment broken reports it in one call (kind, reason, paths). The run ends as blocked with the report in front of the manager. A report never makes a run pass, skips a check or widens the write scope (NF-2026-02655).

### Changed

- The worker prompt states each rule once, plainly and with its reason, instead of repeating it with emphasis (NF-2026-02653).

### Fixed

- The worker learns before it exits that a module it changed is over its line limit, instead of from a refused finalization, and the prompt states the limit that really applies to `process_launcher.py` (NF-2026-02648).
- Worker `validation_run` no longer answers `all_passed` when the full-snapshot run refused the candidate; it names the red neighbour tests (NF-2026-02652).
- A reviewer on a rework round is no longer told to skip the one candidate read that submitting its report requires (NF-2026-02654).
- The Stop-capture budget test no longer depends on the speed of the host. On a fast machine the last capture run finds nothing left and only reports completion; the test read that as a stall. The capture hook itself did not change.

## [0.13.33] - 2026-12-13

0.13.32 was prepared but never tagged, so this is the first published release since 0.13.31 and it also ships everything listed under 0.13.32.

### Added

- Manager context pruning: the rotation handoff carries a decision ledger and an archive index, a rotation takes explicit keep and drop notes and `aiworkhub_manager_topic_close` closes a topic, a compacted Claude Code manager chat is rehydrated with a bounded brief, and Claude turns are captured into Context Graph at Stop.
- Lean manager tools: the `manager_lean` profile lists about 17 tools and routes the rest through `aiworkhub_manager_call` (NF-2026-02521), `aiworkhub_manager_close_card` folds packet, preview and accept into one call (NF-2026-02518), and `review_packet` and accept answer with a compact summary, full on request (NF-2026-01021).
- Review and rework: `reject_review` can amend `immutable_inputs` and `host_commands` on a pending rework (NF-2026-02528), a Claude CLI rework resumes the predecessor session with a findings-only prompt (NF-2026-02519), a card whose candidate the manager already committed by hand can be accepted (NF-2026-02524), and `task_retry_terminal` takes a batch (NF-2026-02537).
- Source Graph indexes `CMakeLists.txt` and `*.cmake` (NF-2026-02527), links SQL in JSON templates and call literals across languages (NF-2026-02507), and `bodygrep` accepts a bounded regular expression run in killable matcher processes (NF-2026-02508).
- `deny_read` globs in `.aiworkhub/config/source_graph.json` keep Source Graph from opening denied paths in any mode (NF-2026-02502), and a local, gitignored deny list keeps private names out of the tracked context stores and is checked before a release cut (NF-2026-02512).
- Recipes: a project recipe version can be retired and each recipe shows its origin (NF-2026-01016); language recipes are seeded only where the repository shows that language, CMake/ctest included (NF-2026-02531).
- Workers see each writable module's remaining size headroom in the prompt (NF-2026-02467); card creation advises on validation paths that neither exist nor are writable (NF-2026-02520) and on objectives that need the network (NF-2026-02514).
- The manager semantic edit may change AIWorkHub project config, validated by each file's own loader and rolled back when invalid (NF-2026-02534); `aiworkhub_manager_development_rules` is listed and its manifest documented (NF-2026-02533).

### Changed

- Accept is faster: it reuses the worker's validation receipt while its inputs are unchanged (NF-2026-02517), trusts the finalizer's green neighbour record and leaves canonical drift to one batched post-accept sweep (NF-2026-02621), re-runs only the neighbour tests whose inputs changed (NF-2026-02582), consults the test-impact map per validation row (NF-2026-02586, NF-2026-02542, NF-2026-02619), and no longer holds the lock other lifecycle writes wait on (NF-2026-02587).
- Heavy validation runs are admitted by measured host load and sized by idle cores (NF-2026-02613, NF-2026-02617, NF-2026-02466), and are served by priority: manager accepts first, then small reruns, then worker finalization, oldest pipeline first (NF-2026-02541, NF-2026-02567).
- The stable MCP launcher hot-swaps to a newer runtime while requests are in flight and the retired child drains late replies (NF-2026-02588); modules needed only for task creation load lazily (NF-2026-02638).
- The dashboard's first connect is measured and shorter, and polling stops while the view is hidden (NF-2026-02629).
- Manager-correction lens policy is one table, so confirmed low and medium code-quality findings are correctable (NF-2026-02530).

### Fixed

- Gates: a changed protected path needs a literal `allowed_writes` entry and raises the card to high risk (NF-2026-02474); hidden Unicode on added lines is refused with the decoded text (NF-2026-02473); host validation never rewrites a sealed candidate path (NF-2026-02523); a failed accept never leaves corrected bytes in the sealed candidate (NF-2026-02543); a correction can repair a failure of the behavioral gate alone (NF-2026-02624).
- Launch: a dependent of a continued (`-c<N>`) or superseded card launches once its successor is accepted (NF-2026-02632, NF-2026-02633).
- Review: reviewer packets and base bytes follow the recorded base commit, not the moved canonical tree (NF-2026-02595, NF-2026-02544), and project the edited ranges instead of whole files (NF-2026-00893); reviewer preparation survives its owner process (NF-2026-02581); launch failures keep their original cause (NF-2026-02606); a transient Claude OAuth refresh failure no longer strands reviewer cards (NF-2026-02622); a finished reviewer is no longer counted as missing (NF-2026-01177); a sealed `validation_failed` candidate gets its required lenses automatically (NF-2026-02539); auto-accept refusals are reported by reason (NF-2026-02596).
- Rework and replay: a replay predecessor is leased against retention GC (NF-2026-02590), a promotion conflict keeps the candidate's hashes and delta (NF-2026-01071), a base-drift conflict falls back to a provider rework (NF-2026-02623), the rebase keeps the on-disk line endings (NF-2026-02602), a replay re-runs only the red neighbour tests (NF-2026-02607), transient Windows sharing violations are retried (NF-2026-02515), and recovery and reject receipts name what happened to the predecessor (NF-2026-02597, NF-2026-02564, NF-2026-02591); reroute accepts an add-only `allowed_writes` amendment (NF-2026-01033).
- Finalization: it never runs inline on the reconciler or a read-only status call (NF-2026-02608), host rows enforce the stall window (NF-2026-02526), tests the sandbox skips run on the host stage before review (NF-2026-02547, NF-2026-02492, NF-2026-02620, NF-2026-02599), a neighbour run that collects nothing is retried once serially (NF-2026-02637), and toolchain receipt drift re-mints the receipt instead of blocking the card (NF-2026-02546, NF-2026-02615).
- Validation trees: gate trees come from one commit (NF-2026-02589), sparse snapshots honour every `.gitattributes` (NF-2026-02618), overlay paths survive a candidate `.gitignore` (NF-2026-02605), declared CMake build directories are writable in the validation lane (NF-2026-02516), and the state of `toolchains.json` is reported (NF-2026-02513).
- Diagnostics: unrunnable neighbour runs, flaky-rerun refusals and combined-tree refusals keep their full cause (NF-2026-02471, NF-2026-02583, NF-2026-02598, NF-2026-00598); one validation-role rule serves create, convert, amend and finalize (NF-2026-02616); a performance metric refusal names the receipt schema, role and missing field (NF-2026-02525).
- Source Graph: `bodygrep` on an unindexed target answers unsupported instead of a complete zero (NF-2026-02535), a file-path target is a file scope (NF-2026-02456), and `CACHEDIR.TAG` cache trees stay out of the manifest fallback (NF-2026-02631).
- Dashboard and console: the manager console keeps its transcript across a session swap and a webview reload (NF-2026-02522), the dashboard recovers from an extension-host restart (NF-2026-02628), a processing card shows its finalizer stage (NF-2026-02604), and Context Graph reports threads whose rows lag the transcript (NF-2026-02532).
- Tests: stores are created from readiness and schema templates (NF-2026-02610), and wall-clock bounds are calibrated to the host load (NF-2026-02548, NF-2026-02612, NF-2026-02635).

## [0.13.32] - 2026-12-07

### Fixed

- Accept selects neighbour tests by relevance, not by count: reach-tier node ids that name a change run uncapped, whole-file reach adds stay capped in testmap-score order, and the direct-importer tier keeps only testmap-related importers (`direct_unrelated:omitted=N`); a reach-cap overflow, an unknown changed name or an unanswered testmap fails closed to the capped tier (NF-2026-02540).
- Task detail never blocks on a cold `PRAGMA quick_check` (NF-2026-02505).
- Validation and finalization: every validating workspace runs `workspace_prepare` (NF-2026-02448), finalization reports `materializing` separately from `validating` (NF-2026-02479), and failure summaries keep every diagnostic line from doctest, ctest, pytest and compiler output (NF-2026-02529).
- Launch: preflight refuses `dependency_not_done` before any claim or spend (NF-2026-02449); recoverable provider quota refusals park the card until the reported reset, read from the Claude CLI's structured weekly/session limit window (NF-2026-02499, NF-2026-02498).
- Accept and rework: promotion merge honours `.gitattributes` `merge=union` (NF-2026-02452), `recover_blocked_rework` accepts retained candidate paths matched by a glob (NF-2026-02494), a validation-only reject on a replay request is refused before any state change (NF-2026-02491), and one `allowed_writes` selector grammar is shared by card creation, amendment and enforcement (NF-2026-02451).
- Review: the reviewer packet keeps a digest for every omitted data file (NF-2026-02450), and a reviewer callback bound to a superseded worker request is labelled as such (NF-2026-02503).
- Source Graph gains a lean `mode="lines"` read with numbered text and a minimal envelope (NF-2026-02509); the density-drop alarm skips file_evidence languages (NF-2026-02510).
- AI Memory search ranks with BM25, applies a relevance floor and matches summaries (NF-2026-02511); the bootstrap hint names only what is missing and `.aiworkhub/quality.json` is documented (NF-2026-02504).

## [0.13.31] - 2026-12-06

### Fixed

- Worker supervisors detach from the MCP server process tree so live workers survive a VS Code window reload and are re-adopted on server restart (NF-2026-02484).
- Validation rows now live on progress evidence instead of a fixed wall clock: the stall watchdog's last progress epoch rides the finalizer heartbeat, per-repo `validation.stall_seconds` and `validation.max_row_seconds` replace the fixed 1800 s cap (default backstop 14400 s), and hung finalization unwinds via cooperative cancel so `retry_finalization` works without a window reload (NF-2026-02486, NF-2026-02478).
- `dispose_request_temp` clears read-only attributes on Windows git object files and retries once, and the quality gate records disposal failures in its execution receipt instead of replacing a passing verdict with `finalize_failed` (NF-2026-02468).
- Combined-tree validation ignores submodule gitlinks in the canonical worktree delta, preventing dirty submodules from failing with `non_regular_seed_forbidden` (NF-2026-02477).
- Finalization neighbour xdist width matches the heavy-slot per-run core budget so concurrent neighbour runs stop oversubscribing the host, and unrunnable neighbour blockers keep their cause by trimming the command first, carrying neighbour rows and recording `host_slot_wait` (NF-2026-02489, NF-2026-02488).
- `dependency_materialized_inputs` is carried across the claim-card swap into launch metadata for both isolated launches and validation-only replays (NF-2026-02493).
- Source Graph `bodygrep` stream-scans an explicitly targeted oversized file line by line instead of returning a false zero; `symbols` binds rows to query tokens or labels fallback honestly (`scope=file_fallback`); `focus` down-ranks vendored third-party paths below first-party matches of equal score without dropping them (NF-2026-02487, NF-2026-02481, NF-2026-02482).
- `manager_callback_watch --follow` rides out transient `callback_store_not_ready` errors (NF-2026-02483).
- Reconciler orphan-claim pass inspects request events instead of calling `ProcessManager.status`, so it never finalizes a worker inline (NF-2026-02470).
- Failure classification and visibility: `*_seed_forbidden` is classified as a workspace-seed failure (not `auth_forbidden`) with brief `first_failure` filled from `blocker_reason`; an exit-0 no-write run with a final message is classified `provider_no_effect:blocked_with_finding` with bounded final text on the card and callback; provider workers keep normal CPU priority and an observed worker MCP connect failure takes precedence over `provider_no_effect` (NF-2026-02480, NF-2026-02453, NF-2026-02464).
- Dashboard: the Tasks inspector no longer overlaps the task list in the fixed-height workspace (NF-2026-02472).
- Restored `process_launcher.py` size-ratchet headroom by extracting a self-contained helper cluster (NF-2026-02469).

## [0.13.30] - 2026-12-04

### Added

- Live worker steering: a manager correction reaches a running worker without killing it.
- The dashboard has a Development Rules window that lists every rule (record bound 200, not the panel bound of 8), the manifest facts and the language total; `no_sample` names the missing manifest (NF-2026-01181, NF-2026-01182).
- The dashboard's top panel is fixed; only the Tasks workspace scrolls.
- A release cut snapshots the four tracked `.aiworkhub` stores (roadmap, NeedFix, AI Memory, KB), refuses and restores on a row regression, and the doctor reports it; NeedFix ids never fall below the highest id ever issued (NF-2026-00986).
- Tests build cards from one shared production-shaped card factory instead of hand-written dicts.

### Fixed

- `roadmap_transition` to `completed` resolves a lost task link with verified commit evidence (`lost_task_commits`) instead of refusing the outcome forever (NF-2026-01193).
- `accept_review` lets an admitted manager correction of a `validation_failed` candidate past the deterministic verification gate, so the correction can repair what failed (NF-2026-01194).
- The quality gate's pytest child gets a short in-repo `--basetemp` (NF-2026-01180) and its check subprocess no longer inherits the MCP server's canonical repository binding (NF-2026-01179).
- The MCP surface gate runs the tool-description reference test (NF-2026-01178).
- A callback ack that arrives after its claim lease expired is accepted as a late ack instead of `batch_not_inflight`; an ack on a batch that was re-claimed is refused as `lease_superseded` (NF-2026-01201).
- The manager callback watcher is published with `--follow` as the default, so it is not restarted after every callback (NF-2026-01197).
- A required-lens reviewer that ends in a provider timeout gets one automatic relaunch on a different model (NF-2026-01206).
- `review_finding_dispose` binds a `validation_failed` candidate by request identity and candidate digest, without the sealed packet digest (NF-2026-01204).
- `allowed_writes` accepts glob entries in repositories with a development rules manifest; rule overlap is conservative and still fails closed (NF-2026-01198).
- `validation_roles` refusals name the combined role `reproduction+regression`, so a one-command bugfix card is not refused (NF-2026-01205).
- The auto-rework out-of-scope refusal carries the base comparison verdict, so a red neighbour test is not rerun on base by hand (NF-2026-01199).
- `agent_launch_task` runs a bounded early-exit probe, so the launch reply does not say `running` for a process that already died (NF-2026-01184).
- `agent_task_status` `first_failure` reports a typed `failure_class` and the provider-error tail for `launch_failed` and `worker_failed` (NF-2026-01190).
- Background test and validation children start at below-normal CPU priority, so the MCP server and dashboard stay responsive (NF-2026-01195).
- `claude_cli` reports a rejected env OAuth token as a typed error, retries once without the token passthrough and marks the lane unhealthy (NF-2026-01183).
- The `vscode_lm` bridge accepts glob `required_outputs` the way the `claude_cli` path does (NF-2026-01186).
- `builtin:syntax` no longer fails a `.tsx`/`.jsx` file whose baseline already fails tree-sitter when the candidate has no more error nodes than the baseline (NF-2026-01187).

## [0.13.29] - 2026-12-04

### Added

- The independent reviewer receives the repository's own scoped development rules and judges changed lines against them.
- `aiworkhub_manager_development_rules` shows, validates and explains the repository's development rules manifest (NF-2026-01174).
- Manager bootstrap states on first contact whether the repository declares development rules and quality checks.
- Source Graph `impact` replies carry `query_symbol`, `result_state` and `incomplete_reason`: a reply is `complete` only when the query resolved to exactly one symbol, no same-name caller was withheld and the caller list was not cut by the edge cap or the row budget, so an empty or short caller list is never read as "no callers".
- The doctor probes `processing` cards whose worker pid is dead and names the repair tool for each problem.
- SDLC outcome metrics report `accepted_throughput`, accepted tasks per hour over the measured window; it is `unknown` below five accepted tasks or when the population was cut.
- The callback outbox detects and reclaims stranded in-flight batches whose lease is empty or unparseable.
- Every confirm-gated MCP tool declares an approval action class, enforced by a contract test.
- A declared-invariant detector flags task status writes without a status preimage predicate, against a shrink-only allowlist.

### Fixed

- The promotion in-flight marker has one owner: it is named `<request_id>.<pid>` and stamps the owner's pid and process start ticks, so a live owner refuses a second workspace and a dead owner's marker is reclaimed instead of blocking promotion. On Windows the owner overwrites its own leftover even while a concurrent reader holds it open.
- An extension root the AppContainer validation sandbox cannot stat is treated as absent instead of crashing every preflight caller (NF-2026-01175).
- Accept resolves the same card's rework negatives on its skills, and `skill_usage` lists the blocking rows (NF-2026-01173).
- The impact selector judges an untracked or git-ignored recorded dependency against disk, not the absent base blob (NF-2026-01169).
- The launcher's dead `promoted` accumulator is deleted and the stale rollback-boundary docstring corrected.

## [0.13.28] - 2026-12-04

### Fixed

- A lens reviewer that the hub measured as never reading the candidate is retired as `could_not_inspect:overlay_unreachable`, and one successor is launched automatically: the next ranked route on another adapter or, when none is left, the next model on the same adapter. A report that calls itself blind still excludes its whole adapter (NF-2026-01096).
- `reviewer_could_not_inspect` names its blind reasons, including `inspected_files_listed_without_measured_read`, and each `per_lens` row keeps the state of its own report instead of flipping when another reviewer for the lens reports (NF-2026-01172).
- A green env-skip validation row that is not routed to the host stage records `env_skip_route_withheld_reason`, and the skip audit falls back to the creation manifest on any Git failure (NF-2026-01170).

## [0.13.27] - 2026-12-03

### Changed

- Runtime Cache generations are now pruned automatically at extension activation: one background pass runs at least 60 s after activation, off the extension-host thread, without any prompt. Obsolete generations are quarantined into the 7-day undo batch and expired batches are purged. The current generation, the latest 3 generations and every live or unknown lease stay protected. The manual Runtime Cache button is unchanged (NF-2026-00967).

### Fixed

- A reviewer for a `validation_failed` target gets its evidence packet: a failed validation row that carries its output tail is static evidence, and a preparation that is still refused ends the reviewer as `reviewer_preparation_refused`, which is never relaunched, instead of `liveness_lost` (NF-2026-01161).
- A `manager_correction` is admitted on a `validation_failed` card whose validation rows all passed and whose only failure is the quality gate, in `accept_preview` and accept alike (NF-2026-01160).
- `manager_ready_at` is stamped once when the review aggregate completes, on every lane including auto-accept; the phase timeline labels the last-reviewer-receipt fallback for older cards and counts a reviewer card's validation, reviewers and manager-wait phases as not applicable instead of unknown (NF-2026-01127).
- The VSIX packaging test retries node with `--preserve-symlinks-main` when the AppContainer lane denies the drive-root lstat, and skips a sparse checkout without the packaging inputs (NF-2026-01136).
- A finalization neighbour run receives the full parametrized test id; an id over the 2048-character bound is marked `test_clipped` and the rerun refuses it instead of passing a truncated id that pytest reports as not found (NF-2026-01166).
- Accept neighbour selection includes tests that stub a changed symbol by name or copy a module list (NF-2026-01146).
- A `manager_correction` re-runs a failed host validation stage on the corrected bytes (NF-2026-01159).
- Validation auto-rework does not relaunch a card whose failing tests lie outside its `allowed_writes` (NF-2026-01157).
- A `validation_only` reject passes the replay gate even when the terminal category is `candidate_code` (NF-2026-01156).
- A clean reviewer whose audit key is gone but whose metadata remains is sealed instead of reported `could_not_inspect` (NF-2026-01158).
- An auth-killed provider attempt records its worktree delta, so `task_retry_terminal` carries the partial work (NF-2026-01152).
- `review_packet` prefills a dispose call for every undisposed `process_limit` observation (NF-2026-01164), and overlay-readable reduced data-file rows are listed readable instead of escalated as `process_limit` (NF-2026-01163).
- `citation_drift` resolves a citation of a `def` line through the symbol's new start (NF-2026-01165).
- Claude workers in the AppContainer lane no longer get a shell tool, which started PowerShell at `C:\` and reported false success (NF-2026-01144).
- Worker instructions name semantic create for a new file instead of built-in Write (NF-2026-01143).
- Claude CLI: auth preflight, effort policy, the AppContainer hint and per-request SID, the approval boundary, and refusal of an unwinnable card (NF-2026-00793).
- The manager contract names the operator recipes, and `recipe_list`/`recipe_usage` no longer show the 15 hub-internal recipes as dead code (NF-2026-01153).
- The manager console renders every recorded event type with its data, like the worker view (NF-2026-00980).
- Extension: the refresh-interval leak, the VS Code LM consent cache, oversized-response diagnostics and the Source Graph readiness retry (NF-2026-00303).
- The storage janitor treats a busy advisory lock as a skipped step instead of filing a failure NeedFix (NF-2026-01162).
- `release_cut` no longer reruns the whole suite on every cut: pytest basetemp reads stay out of the test-impact map, so selection, resume and carry work again (NF-2026-01148), and the recorder and selector share one `.scratch` predicate (NF-2026-01154).
- An edit of `scripts/release_cut.py` is no longer marked critical by a `/release` path substring, which ran the worker and three reviewers on Opus at max effort (NF-2026-01151).
- The env-skip audit does not withhold a green row when 64 or more skip locations parse fully (NF-2026-01150).
- Tests: the heap census test no longer hangs in `gc.collect()` inside a long-lived xdist worker (NF-2026-01147), the test git helper no longer raises in a reader thread on an undecodable path (NF-2026-01149), and the usage-ledger test no longer reads the host `~/.claude/projects` (NF-2026-01155).

## [0.13.26] - 2026-12-03

0.13.25 was prepared but never tagged; its fixes ship in this release and are listed after this wave's.

### Fixed

- A reviewer whose inspected file hashes match the candidate is no longer reported `could_not_inspect` on missing telemetry alone; the ledger and process-limit signals still apply, and a blind verdict names the branch that fired, e.g. `could_not_inspect:zero_telemetry` (NF-2026-01140).
- After `validation_only_replay`, a fresh reviewer evaluates the new candidate instead of returning the earlier reviewer's cached report (NF-2026-01102).
- A HIGH reviewer finding can be lifted by a confirmed disposition plus a validated `manager_correction`; CRITICAL stays non-correctable (NF-2026-01105).
- A blocking `code_quality` finding can be dismissed with contract-cited counter-evidence or corrected, like a correctness or security finding (NF-2026-01138).
- `manager_correction` can create and delete files inside `allowed_writes` (NF-2026-01104).
- `accept_preview` runs the cheap checks of a proposed `manager_correction`, so it no longer reports unblocked for a correction that accept then refuses (NF-2026-01106).
- Accept neighbour selection includes test files that reach a changed symbol, closing a gap the release suite used to catch (NF-2026-01130).
- A host-stage result is keyed on the canonical base inputs, so a canonical fix of a neighbour test re-runs the stage instead of replaying the stale failure (NF-2026-01129).
- `reject_review` takes `validation_only=true` to replay validation on the retained candidate without asking for a code change (NF-2026-01107), and such a reject does not count toward the reject cap (NF-2026-01142).
- The review packet, accept preview and reject prefill state `reject_count`/`reject_cap` and warn before the reject that continues the card as `<task>-c1`; the reject reply names the continuation (NF-2026-01111).
- A `base_drift` reject of a validation-only replay starts a new replay when the base moved instead of leaving the card pending and unclaimed; the same base is never replayed twice (NF-2026-01139).
- A validation row can set allowlisted environment variables with leading `NAME=VALUE` assignments such as `QT_QPA_PLATFORM=offscreen` (NF-2026-01108).
- One validation row can serve both the reproduction and the regression role, so a bugfix card no longer declares the same command twice (NF-2026-01110).
- The validation receipt names the absolute lane interpreter that ran (`executes_as`), not a normalized `python3` that may be the Windows Store alias (NF-2026-01109).
- A `claude_cli` launch that ends on `claude_subscription_session_refresh_required` refreshes and relaunches automatically, and every skipped retry names its reason (NF-2026-01113).
- An unreadable Kilo auth file is reported unavailable instead of crashing preflight (NF-2026-01135).
- `release_cut` has a built-in hang watchdog: a stalled suite is ended with a stack dump and a failure summary, and a leaked writer cannot hold the stall guard open (NF-2026-01097, NF-2026-01134).
- `release_cut` keeps bump-only projections and release documents out of the test-impact diff, so a cut or resume runs the tests the change reaches instead of the whole suite (NF-2026-01132).
- A stalled or killed host/WSL suite resumes from the nodes that have not finished instead of from zero (NF-2026-01131).
- The real-git `release_cut` tests skip where the lane's native git cannot read its working directory (NF-2026-01133).
- Worker MCP runtime and OpenCode config provisioning moved from `worker_workspace.py` to `worker_runtime_provisioning.py`, restoring module-size headroom (NF-2026-01137).
- A clean reviewer's verdict is sealed from the card's receipt before accept, so the target accept no longer reports `could_not_inspect` for a reviewer that read the candidate.
- The quality reviewer reads, and the destructive-diff check measures, extensionless shebang scripts like any other changed file (NF-2026-01100, NF-2026-01125).
- The review packet never drops `diff.changed_paths` while `changed_path_count > 0`, and a reviewer launch refuses a packet whose changed paths are empty (NF-2026-01101).
- Reviewer callbacks name their target card, and the callback watch no longer wakes for a card that is already decided (NF-2026-01112).
- `manager_correction`: the patch applier matches context CRLF/LF-insensitively, and the receipt accepts empty `finding_ids` when the correction carries `manager_measured` (NF-2026-01116, NF-2026-01103).
- Overlapping `allowed_writes` between worktree cards is an advisory `merge_risk`; the launch collision guard no longer refuses it, and the accept-time three-way merge stays the gate (NF-2026-01126).
- `host_commands` refuses a shell operator token at card create, and a `continue_capped` successor keeps `host_commands` and `host_sweep` (NF-2026-01123, NF-2026-01118).
- `forbidden` restricts writes only; tracked dot-paths such as `.github/**` are readable, and only real private state and credential files stay private (NF-2026-01119, NF-2026-01120).
- Supersede without a replacement refuses while live cards still depend on the superseded card (NF-2026-01121).
- The AppContainer validation-lane child gets the real user profile as `USERPROFILE`, so Windows PowerShell 5.1 runs in FullLanguage instead of ConstrainedLanguage (NF-2026-01128).
- Windows sandbox validation refuses `bash`/`sh`/`wsl` command heads before spawn with a named reason, and card create warns about them (NF-2026-01079).
- A host-stage result is keyed on the stage implementation digest (runtime version plus stage source), so a failed result written by an older implementation is renamed aside and re-run instead of replaying forever (NF-2026-01087).

## [0.13.24] - 2026-12-02

### Fixed

- Worker Source Graph `file` mode serves a confined, bounded raw window (200-line head, 48 KiB cap, `next_file_window` paging) for files the graph does not index and for absolute paths under a card's `read_roots`, so an OpenCode worker, whose native read tool is denied, can read them. The window honours `deny_read`, refuses path escape, symlink/junction components, binary and oversized files, and counts as a fallback hit, never a live graph hit (NF-2026-01092).
- `read_roots` cards: the Landlock sandbox grants read access to the directories of the worker-read authority SQLite databases, so worker Source Graph no longer fails with `authority_source_graph_db_unreadable` (NF-2026-01093).
- Claude advisor: the hub resolves the executor model (launch, then card, then the `claude_cli` route default from the workforce catalog) and records `executor_model_source` in the launch event, so the advisor setting applies to the model that actually runs (NF-2026-01094).
- Advisor metrics: each run records `advisor_call_count`, `advisor_cost_usd` and `advisor_model` from the provider usage (calls deduplicated by block id, cost taken from the advisor's own `modelUsage` entry, zero when no call was made), and outcome metrics count reviewer findings per run (NF-2026-01095).

## [0.13.23] - 2026-12-01

### Fixed

- A clean reviewer's sighted verdict is sealed in the process ledger before the review chain archives it, so the target accept no longer reports `reviewer_could_not_inspect` for a reviewer that did read the candidate (NF-2026-01086).
- The host validation stage gives each command a stage-owned `LOCALAPPDATA`/`APPDATA` under its home, so an AppContainer launch inside a host-stage test no longer fails with `ERROR_ENVVAR_NOT_FOUND` (NF-2026-01084).
- `worker_supervisor.py` run as a direct script imports its sibling modules under `PYTHONSAFEPATH=1` (NF-2026-00992).
- Finalize no longer requires an immutable input that the card never declared and the seed never materialized (NF-2026-01076).
- A reviewer report whose `inspected_files` leaves changed paths out is refused (NF-2026-01078).
- A failing host validation stage step describes itself: each command keeps bounded `stdout`/`stderr` logs in the stage dir, and its row names the executable and `PATH`. On POSIX, unregistered system tools such as `cmake` resolve on the validation-lane `PATH` before an ambient pip shim (NF-2026-01090).
- The route failure circuit counts dead starts on every editor-bridge route (`vscode_lm`, `glm_vscode_lm`, `deepseek_vscode_lm`), so a reviewer route that dies at start is rested instead of picked again (NF-2026-01091).
- The Landlock read allow-list for `read_roots` cards includes `.aiworkhub/project.json`, so worker Source Graph no longer fails with `manifest_unreadable` (NF-2026-01089).
- A rework relaunched after `validation_failed` carries the manager's feedback as a bounded section of its reason (NF-2026-00999).
- The auto-accept lane no longer fails a clean candidate while host validation is still pending (NF-2026-00984).
- The JS syntax guard runs inside the AppContainer sandbox and never fails open (NF-2026-01088).
- A provider-limit launch refusal queues the card instead of blocking it.
- Neighbour tests pin the isolated tree's pytest config and name every red test.
- A manager correction at accept keeps the reviewer bound to the sealed candidate.
- `semantic_edit` create fills an existing zero-byte required-output placeholder.

## [0.13.22] - 2026-12-01

### Fixed

- The host validation stage keeps its scratch under a short in-repo root, so a nested helper's working directory stays under the Windows path limit and correct candidates are no longer failed by the host stage (NF-2026-01081).
- Task creation refuses a validation row that starts with `{python}`: card validation never expands that placeholder, so such a card used to fail only at launch (NF-2026-01080).
- The Claude advisor setting is per project: the dashboard writes only the bound repository's setting.
- Advisor cost partition: the accepted-attempt cost is joined per card instead of reported UNKNOWN.
- A sparse worker worktree seeds every file a triggered quality-gate check reads.
- `citation_drift` checks only documentation lines the candidate left unchanged and maps cited lines through the diff.
- A blind reviewer lens that could not inspect the candidate is reported as `could_not_inspect`.

### Changed

- Manager MCP surface (NF-2026-00977): listed manager tools 118 -> 116 (`MANAGER_LISTED_CEILING` = 116). `aiworkhub_review_packet` owns the review question: `view="checklist"` (with `task_ids`/`batch_label`) returns the grouped review checklist, and `aiworkhub_task_review_summarize` is now a deprecated alias of it. `aiworkhub_completion_inbox` owns the review-queue question, and `aiworkhub_task_review_queue` is now a deprecated alias of it. Both old names stay callable by exact name until 0.14.0 (`MCP_FOLDED_TOOL_ALIASES`) and return byte-identical replies; parity tests are in `tests/test_mcp_tool_fold_alias_parity_nf00977.py`.
- Kept listed, with reasons in `MCP_FOLD_KEPT_REASONS`:
  - `aiworkhub_agent_task_status` is a ToolSearch select name.
  - `aiworkhub_task_codex_handoff` is pinned as the surviving tool of the markdown facet alias.
  - `aiworkhub_task_show` and `aiworkhub_completion_inbox` gained no view parameter because their input schemas are frozen in `tests/mcp_stdio_client_smoke.py`.
- Measured per-tool 30-day call table: every listed manager tool is `calls_30d = null` (unmeasured). The worker sandbox cannot read `.aiworkhub/runtime`, and the repository audit ledger records write-gate actions only, so no tool was unlisted as zero-call. The <= 70 target is not met: the 46 tools above it stay listed until a card that can read the ledger re-measures them.

## [0.13.21] - 2026-11-30

### Added

- Dashboard Settings: a Claude advisor control picks the advisor model, or turns it off, from the WorkHub panel.
- README: the root README shows the architecture and Source Graph diagrams; the Marketplace hero is re-rendered from the refreshed SVG.

### Fixed

- The callback dispatcher survives a legacy `callback_outbox` UNIQUE collision: the route rebind is UNIQUE-safe, `ensure_started` keeps running, and the reconcile error reaches health with host paths redacted (NF-2026-01064).
- A reviewer verdict is refused without a Source Graph read of a changed path; blind lenses receive the changed-path hashes, and the reviewer receipt schema admits the optional `report.inspected_files` key.

## [0.13.20] - 2026-11-30

### Added

- Settings: `aiworkhub.claudeAdvisorModel` turns the Claude Code advisor on or off for Claude workers, and every attempt records its advisor status so the advisor's effect is measured separately.
- Two-machine KB and AI Memory sync through a git union-merged journal.
- Provider-neutral manager mailbox with a start-ticks-verified OpenCode route.
- README: an "Everything AIWorkHub does today" section with one line per shipped feature.
- Refreshed hero, architecture, Source Graph, ecosystem and social-preview images that show the system as it is today.

### Fixed

- The read_roots Landlock allow-list keeps the worker's read access to its own toolchain and repo.
- bodygrep reports a truncated or unsearched scan as incomplete, never as a clean zero.
- The accept gate keeps the replay's security lens and verifies the exact bound reviewer set (NF-2026-01054, NF-2026-01055).
- A justified rework that needs no code change ends review_ready with a `no_change_needed` outcome instead of `rework_no_delta` (NF-2026-01060).
- An unbound or cross-candidate constant reviewer report never clears a lens, and a reviewer provider with 0.0 acceptance is demoted (NF-2026-01056).
- `task_create` refuses a deny_read glob beneath an outside or cyclic directory link, with a hint naming the link (NF-2026-01062).

## [0.13.19] - 2026-11-29

### Added

- Dashboard: a header button next to Refresh collapses and expands the status tiles, and the collapsed Manager Chat "Expand" control stays reachable below 900px.

### Fixed

- Accept retry reuses passing validation rows whose input digest is unchanged and reruns only failed or changed ones (NF-2026-01043).
- The automatic `validation_environment` replay key includes the canonical base, so a new base earns a new replay (NF-2026-01040).
- `validation_failed_packet` names the owner's uncommitted canonical files seeded into the worker (`dirty_at_seed`) (NF-2026-01042); accept refuses a `dirty_at_seed` path before running validation, and a seed the owner committed unchanged is promotable (NF-2026-01038).
- An empty-findings reviewer report with no candidate-bound inspection evidence leaves its lens blind, not verified (NF-2026-01039).
- Source Graph file mode never answers `not_found` for an existing file added after the index was built (NF-2026-01041).
- AppContainer grants on shared ancestors survive a concurrent launch's teardown, so git `getcwd` never fails in a parallel validation (NF-2026-01044); git-spawning test fixtures skip where native git cannot start (NF-2026-01046); process-spawning tests keep their cwd under the 258-character lane limit (NF-2026-01051); the vscode_lm bridge diagnostic test writes its node harness under `tmp_path` (NF-2026-01048).
- Neighbour-test reruns: a red set over the 20-node report cap still reruns and is compared on base, the failure digest carries node ids past its message cap, and a parametrize id with braces or a tilde no longer refuses the whole rerun.

## [0.13.18] - 2026-11-28

### Fixed

- Linux Landlock validation names why chmod has no metadata broker (`not_linux`, `listener_transfer_failed` when WSL init already holds the seccomp listener and the transfer returns `EBUSY`, `probe_exit:<rc>`, `probe_error:<name>`), and the real broker tests skip on such hosts instead of failing (NF-2026-01031).
- Reviewer preparation skips a literal `read_first` path absent from canonical instead of failing every reviewer of the card forever (`read_first` is add-only); globs, outside-repo paths and symlink components still refuse (NF-2026-01036).
- An oversized single-file candidate yields a bounded diff-aware reviewer packet instead of `quality_review_packet_too_large` (NF-2026-01007).
- Source Graph keeps one durable cross-process single-writer owner per repository (NF-2026-01012).
- `needfix_convert` never adopts an unrelated pre-existing card for a reused NeedFix id (NF-2026-01032).
- CI: the multicore extraction test pins its worker ceiling, so a 4-core runner stays green.

## [0.13.17] - 2026-11-28

### Added

- Wave mini-roadmap authoring: manager-only, exact-name-callable tools `aiworkhub_roadmap_wave_open` (an `in_progress` wave per milestone; `supersedes` carries the predecessor's not-yet-accepted goals with their tasks and archives it with a `superseded_by` event), `aiworkhub_roadmap_wave_goal_upsert` / `aiworkhub_roadmap_wave_goal_remove` (guarded by `item_revision`; removing a goal with unaccepted tasks needs `force` plus a recorded reason), `aiworkhub_roadmap_wave_attach` (a goal's first task, or a NeedFix's converted task, in one transaction with one `wave_goal_task_attached` event), the read-only `aiworkhub_roadmap_wave_status` (current-wave projection plus completion verdict) and `aiworkhub_roadmap_wave_rollover` (wave_open superseding the current wave). Every write refuses with a typed reason and a retry is `already_applied`; completion stays evidence-only through `reconcile_wave_completion` (NF-2026-00987).

### Changed

- Small fixes batch A: Windows pending-delete `PermissionError` on the terminal-authority key `O_EXCL` create now retries in the bounded loop; `_chmod_dir_nofollow` is a true Windows no-op; the Source Graph extraction ceiling derives from observed CPU capacity minus reserve instead of a hardcoded 8; `advance_record` requires a non-empty `expected_state_digest`; the repo-root ancestor symlink-swap test bootstraps its swap target (NF-2026-00022, NF-2026-00670, NF-2026-00562, NF-2026-00579, NF-2026-00020).

- Quality gate sparse fill: `SPARSE_TOOLCHAIN_INPUT_ROOTS` now includes `docs/assets`, so a sparse validation tree gets the tracked raster assets `vscode-extension/test/extension-static.test.js` asserts under the repository root and the extension-regression gate no longer fails "missing local raster asset" (NF-2026-00983).

- Shared POLICY: every rendered instruction projection (CLAUDE.md, AGENTS.md, `.github/copilot-instructions.md`, `docs/AIWORKHUB_TOOL_USE_POLICY.md` and the generated tool instructions) carries the "Incremental by default:" principle: a check, test run, scan or validation never re-verifies unchanged inputs, results are keyed by a content digest, a miss fails closed to the full check, and a rerun after a failure resumes from the failed items (NF-2026-00975).

### Fixed

- Release cut test selection: an unmapped changed path no longer forces the full suite; it widens the selection by the tests that name it, and fails closed to the full suite only when no test references it. A rerun of the same version resumes from the failed test nodes plus what changed since, through `.scratch/release/VERSION/resume.json` (`aiworkhub.release_cut.resume.v1`, keyed by HEAD); a recorded node pytest no longer collects (exit 4 serially, 5 under xdist) drops the resume entry and runs the normal selection, on the host and in WSL (NF-2026-00976).
- Manager console rotation: the successor session runs one automatic continue turn worded from its handoff (a mechanical handoff says so), so the chat no longer stalls after a rotation; a continue turn that rotates again does not chain another continue, a failed continue is recorded on the successor, and callbacks keep waking the active session (NF-2026-00979).
- Quality gate: a truncated failing-check summary keeps the lines that name the failure (`failed with exit code`, `not ok`, `✖`, `AssertionError`, `Error:`) with two lines of context ahead of the head/tail window, so a sandbox-only failure names its test instead of being cut away (NF-2026-00982).
- Linux and hosted-project fixes (reported from a Linux host): AIWorkHub never defines a virtual `Z:` drive; validation accepts host toolchain argv paths (`cmake -D<VAR>=<path>` beneath a card's `read_roots`, and a `ctest --test-dir` build dir created by an earlier `cmake -B` row); Node validation rows seed the AIWorkHub extension's tracked repository assets; template classification selects `custom_validation` for non-Python cards; blocked-card recovery accepts a retained candidate that deletes files; finalization "neighbour tests unrunnable" records its real cause; `task_amend_pending` edits `objective` and `required_outputs` on a never-launched card; Source Graph indexes systemd/udev/INI config files as plain text; the tool-guard hook no longer dead-ends a session whose AIWorkHub MCP is not loaded; the Linux worker sandbox enforces a read allow-list; AIWorkHub host-local files stay out of a hosted repo's git; `manager_correction` returns after writing canonical files; `manager_callback_watch --follow` streams one JSON line per callback; the auto reviewer is never launched with an unlaunchable runner (NF-2026-01017, NF-2026-01011, NF-2026-01015, NF-2026-01024, NF-2026-01025, NF-2026-01022, NF-2026-01027, NF-2026-01019, NF-2026-01014, NF-2026-01004, NF-2026-01013, NF-2026-01008, NF-2026-01020, NF-2026-01009).
- Host validation stage uses a short repo-local TEMP/basetemp, so nested helper paths stay under the Windows path limit in deep repositories (NF-2026-01006).
- Windows AppContainer stat broker: a denied stat of an entry inside a brokered ancestor directory reads as not found, so pytest's rootdir search no longer fails with `PermissionError` on a parent `pyproject.toml` (NF-2026-01028).
- Promotion no longer refuses a clean file as `promotion_canonical_dirty_at_seed` in `core.autocrlf` repositories: a seeded path counts as dirty only when its bytes differ from the base blob beyond line endings, whatever the ambient Git config (NF-2026-01029).
- OpenCode workers get their tools again (lost in 0.13.16) and worker tool names keep the `awh_` prefix (NF-2026-00993).
- Review pipeline: a locked review transition is retried instead of discarding a completed attempt; the review-recovery scan is time-bounded; reviewer source evidence uses bounded enclosing-symbol context with a water-filled per-path budget; storage quarantine re-checks live combined-validation unions (NF-2026-00856, NF-2026-00853, NF-2026-00761).
- Fix batches 02, 04, 10, 11, 12, 14, 19 and 21: retained candidate identity on retry, process-launcher reachability, Windows MCP bridge hard links, stale-candidate reviewer launch, quality-evidence gaps, Windows worker_workspace test triage, review calibration corpus and Development Rules detector coverage (NF-2026-00589, NF-2026-00328, NF-2026-00036, NF-2026-00794, NF-2026-00468, NF-2026-00019, NF-2026-00936, NF-2026-00870).

## [0.13.16] - 2026-11-27

### Changed

- MCP tool names: the 20 unprefixed NeedFix and Roadmap tools are registered under `aiworkhub_`-prefixed names (`needfix_list` -> `aiworkhub_needfix_list`, ..., `roadmap_link_task` -> `aiworkhub_roadmap_link_task`; all 13 `needfix_*` and 7 `roadmap_*` tools). Each old name stays callable on the manager surface as a deprecated rename alias (unlisted, reply stamped `deprecated_alias`) and will be removed in 0.14.0. The deprecated facet aliases `needfix_count` and `aiworkhub_task_codex_handoff_markdown` stay callable but are no longer listed on the manager surface (manager listed tools 118 -> 116) (NF-2026-00964).
- MCP stdio (phase 1): both stdio servers (the stdlib `server` fallback and the worker `stdio_fastmcp`) now negotiate `initialize`: a requested `protocolVersion` in `2024-11-05`/`2025-03-26`/`2025-06-18`/`2025-11-25` is echoed, and a missing, non-string or unknown one answers `2025-11-25` (previously always `2024-11-05`). Both `tools/list` replies list tools sorted by name and add `resultType: "complete"`, `ttlMs: 300000` and `cacheScope: "private"`; worker `tools/list` entries now carry the same `annotations` hints as the server path. The version tuple and negotiation helper live once in `stdio_fastmcp` (NF-2026-00965).
- MCP 2026-07-28 (phase 2): both stdio servers also speak the stateless `2026-07-28` protocol. A request whose `_meta["io.modelcontextprotocol/protocolVersion"]` is `2026-07-28` is served without `initialize`: `server/discover` answers capabilities, instructions and tools with `ttlMs`/`cacheScope`; every result carries `resultType: "complete"`; an unknown version answers `-32022` and a missing required client capability `-32021`. With the `io.modelcontextprotocol/tasks` extension declared, `aiworkhub_agent_launch_task` returns a task (`taskId` = the launch request id, `ttlMs`, `pollIntervalMs`) and `tasks/get` / `tasks/cancel` map onto `aiworkhub_agent_task_status` / `aiworkhub_agent_cancel_task`, with launcher states folded into `working`/`completed`/`failed`/`cancelled`. Requests without `_meta` keep the `initialize` path byte-for-byte (NF-2026-00973).

### Fixed

- Process-event ledger: a single-key `latest_event` lookup reads only that key's own lines through a per-archive key index (key -> line offsets) that is built once per immutable rotated archive and persisted beside the checkpoints, validated by (name, size, mtime_ns) and a payload sha256; the active file's index is extended by appended bytes only. A missing, stale, corrupt or non-verifying index is rebuilt or falls back to the exact scan with the same answer. Previously every lookup raw-scanned the whole rotated history, and the dashboard server, asking once per card, streamed 50 archives / 2.4 GB continuously at about 1.2 cores. Task retention now asks only for the five fields its fence reads (NF-2026-00966).
- Quality gate sparse fill: `SPARSE_TOOLCHAIN_INPUT_ROOTS` includes `vscode-extension`, so a sparse validation tree gets the tracked `vscode-extension/` files from the canonical root and the `extension-regression` check (`npm --prefix vscode-extension test`) no longer fails ENOENT on `vscode-extension/package.json` for cards that change an extension file. Existing fill rules are unchanged: tracked files only, never overwrite, changed paths keep the candidate's bytes, symlinks refused, partial copies cleaned up (NF-2026-00970).

## [0.13.15] - 2026-11-26

### Fixed

- Linux hosts: the callback-watcher command published by the Stop guard and the manager contract names the exact interpreter and `PYTHONPATH` the server runs under, so it no longer fails with `ModuleNotFoundError` when the bundled runtime is not importable from the system Python; when no package parent can be found the guard says so instead of publishing a command known to fail (NF-2026-02438).
- Process-event ledger: an unchanged status snapshot is no longer re-appended on every reconcile pass (one request had written 2,808 identical rows, another 71k); rotated archives beyond eight active-file generations are compacted, removing only pure-duplicate rows, with bounded work per rotation and no rewrite of an out-of-order archive while a spill exists (measured: 49 segments, 2.3 GB); the per-request projection cache keeps up to 4096 keys inside a 64 MiB byte budget, so status calls stop re-reading all history (NF-2026-02443).
- Accept: red finalization neighbour tests stop the card before `review_ready` on the route a failing declared validation takes, and `review_packet`/`accept_preview` name the failed tests; accept refuses from a recorded test verdict on the same tree instead of re-running it, and re-runs a record that proved nothing (unrunnable or environment-blocked) (NF-2026-02436). The neighbour lane names failed tests from the full-output digest and caps the xdist width by available memory (NF-2026-02435, NF-2026-02434).
- Review: `accept_preview` reports a queued auto-review instead of `required_reviewer_missing` with `reviewer_running: false` (NF-2026-02440); the callback review digest carries the real `open_finding_count` and a `review_phase` that tells the two `review_ready` wakes apart (NF-2026-02439); the `accept_review` tool description documents the `manager_measured`, `validation:<i>` and `manager:` evidence ids (NF-2026-02437).
- A reject lesson derives its own canonical evidence reference, so it reaches AI Memory (NF-2026-02442).
- Worker Source Graph `bodygrep` shows live-overlay files under a directory or prefix target (NF-2026-02441).
- Windows: the `opencode models` probe runs from the executable's own directory inside a kill-on-close job, so the long-lived process opencode leaves behind no longer holds the caller's working directory (pytest tmp dirs, worktrees and scratch stayed undeletable, failing the release suite with WinError 32) (NF-2026-02445, NF-2026-02447).

## [0.13.14] - 2026-11-25

### Added

- `needfix_convert` takes a launch option: convert a NeedFix and launch its card in one call, through the same launch gates (NF-2026-02175).
- `accept_review` records per-sub-phase timing, so the cost of a slow accept (about 190 s for a medium card) can be attributed to its phase (NF-2026-02425).

### Fixed

- Manager Chat panel: a `review_ready`/`worker_failed` wake is never delivered for a card that is already terminal and never redelivered once delivered (NF-2026-02406); the session rotates before the provider's observed auto-compaction point (NF-2026-02420); a turn's teardown tree-kills the worker supervisors its per-turn MCP server launched on Windows (NF-2026-02423); a Claude turn no longer ends on a zero-usage result for an injected task notification, which cut answers short and left empty handoffs (NF-2026-02424).
- Callbacks: rows for a card created by a Claude or Codex session stay on that creator's thread instead of moving to the seated Manager Chat session (NF-2026-02430); the Claude manager contract, dispatcher health and callback docs name the `manager_callback_watch` wake loop (NF-2026-02415).
- Storage: terminal task worktrees and worker logs are reclaimed on a long-running host, where 114 worktree directories held 44 GB and logs 4.7 GB (NF-2026-02412); a workspace held by a live candidate is no longer reported as a cleanup failure (NF-2026-02399); `release_cut` prunes earlier versions' host pytest basetemps in the background (46.87 GB measured) and never follows a link out of the repository (NF-2026-02429).
- Worker workspaces: creating a workspace for a path that is not its git toplevel is refused with `repo_not_git_toplevel` instead of registering worktrees in an enclosing repository, and `GIT_CEILING_DIRECTORIES` is kept (NF-2026-02428).
- Review: a reviewer whose terminal receipt is gone is never replayed; that lens gets a fresh reviewer (NF-2026-02397). `review_packet` attaches per-finding diff context (NF-2026-02396), reads changed-path callers from the candidate and never reports `complete: true` after dropping a caller (NF-2026-01145), and treats an empty `request_ids` beside `request_id` as absent (NF-2026-02426).
- Accept: neighbour tests that import or monkeypatch a changed module are never cut by the 12-file cap (NF-2026-02390), and a neighbour-test refusal always names the failing tests or carries the output tail (NF-2026-02408); `stored_hash_mismatch` names the paths and the cause (NF-2026-02409); combined validation trees run the repository `workspace_prepare` hook (NF-2026-02410); the host validation stage accepts env-skip-routed rows with a quoted multi-word argument (NF-2026-02400); the accept auto-commit stages only the promoted paths git reports changed, so a deletion already absent from disk and index no longer fails with `git_add_failed` (NF-2026-02401).
- Validation: a declared command killed at its per-command deadline stops the batch; every later step is reported `skipped_after_timeout` instead of running on the half-built tree, and the batch carries the runner-measured `validation_command_timed_out` signature, so it is routed to the validation-only replay as `validation_environment` instead of being rejected as candidate code (NF-2026-02096).
- Task lifecycle: `task_archive` refuses a card an open NeedFix still holds (NF-2026-02398); a capped continuation of an already-continued card numbers on the chain root (`X-c2`, never `X-c1-c1`) (NF-2026-02418); a queued launch's original request id points to the request that relaunched it (NF-2026-02411); a write-gated reconcile leaves a dead finalizer `finalizing` instead of deciding `finalize_failed` (NF-2026-02417); a takeover finalizer validating a normally exited worker reports `finalizing`, not lost (NF-2026-01966).
- Routing: `claude_*` runners prefer `claude_cli` over `vscode_lm` (NF-2026-01343); NeedFix preview and convert refuse a runner that launch would refuse with `workforce_route_absent` (NF-2026-02328), and an invalid `work_kind` or missing behavioural validation roles before any NeedFix is promoted, naming the allowed values (NF-2026-02403); the opencode models probe record persists across MCP processes (NF-2026-02421); a `vscode_lm` credential rejection trips the route circuit, a reviewer route whose credential has not recovered is kept only as the last resort, and a lens's dead earlier reviewer attempts are archived once a replacement verifies it (NF-2026-02404).
- Performance and memory: the `aiworkhub_completion_inbox` reply on an empty queue shrinks from 64 KB to under 16 KB (NF-2026-02395); task hygiene runs card-local fences before the dependency scan and never scans archived or decided cards (NF-2026-02419); the `closure_events` cold path prefilters ledger lines before parsing them (NF-2026-02422); the arena cap and per-call heap trim also apply on the mcp-SDK backend, with backend and peak attribution in the heap census (NF-2026-02407).

### Changed

- The quality-reviewer cluster moved from `process_launcher.py` into `process_launcher_quality_reviewer.py`; the module-size ratchet cap drops to 13253 lines (NF-2026-02379).
- Release-cut timing tests hold under full-suite xdist load (NF-2026-02313).

## [0.13.13] - 2026-11-24

### Fixed

- Manager Chat panel works when Claude is the selected coordinator: a message sent from the panel no longer fails with `verified_manager_identity_required`. The panel is verified through the window's own bound route (window id, repository, selected provider and the extension-host process in its ancestry) and runs as a `manager_console` identity without callback rights; a Claude Code session keeps its own identity and lane (NF-2026-02393).
- The accept-time host validation stage keeps its per-command pytest scratch and fallback HOME under `.aiworkhub/temp/host_stage/<request_id>` instead of `.aiworkhub/runtime/host_stage`, which the worktree ownership guard treats as foreign, so tests that set their own worktree root no longer fail with `gc_workspace_shape_mismatch`; the scratch is removed when the stage finishes (NF-2026-02394).

## [0.13.12] - 2026-11-23

### Fixed

- Automatic quality reviewers: a lens that already holds a live or verified reviewer is skipped instead of launched again; the route's adapter is checked before launch, and one that cannot be pinned is recorded as `adapter_unpinnable` without starting a process; a reviewer is never started against a rejected or superseded candidate, and one launched while a reject landed is cancelled (NF-2026-02388).
- Concurrent quality reviewers of one candidate keep their candidate Source Graph overlay: the composed base pin survives a concurrent pin and a canonical republish, and a pin still in use is never pruned (NF-2026-02385). On Linux the second reviewer no longer loses its changed files to a shared writer lock: each candidate overlay database takes its own lease, and the canonical `index.lock` is unchanged (NF-2026-02391).
- Windows AppContainer worker: `dotnet run` works in the validation lane and the worker shell gets the request-scoped .NET environment (NF-2026-02383).
- `review_packet` honours `max_bytes` by compacting passed `destructive_diff` and `citation_drift` rows first; reviewer findings, observations and the finding ids a dispose needs are dropped last (NF-2026-02386).
- A rework whose overlay exceeds the size limit carries oversized inherited files hash-only instead of failing the relaunch, and the predecessor workspace stays alive when a successor launch fails (NF-2026-02384).
- A validation-only replay verifies paths the predecessor sealed as deleted (NF-2026-02380).
- The accept-time host validation stage keeps its pytest scratch and fallback HOME outside the candidate tree, so tests that set their own worktree root no longer fail with `gc_workspace_shape_mismatch`.
- Three load-flaky host tests measure only their own work (NF-2026-02378).
- A byte-identical rework replay carries its predecessor's verified reviewer receipts forward instead of paying for a second reviewer pass; the carry needs the same candidate digest and the same contract identity, both sealed at reject time, and an amended contract or a one-byte difference still needs fresh reviewers (NF-2026-02293).
- The sparse toolchain fill no longer leaves copied files in the sealed review worktree, so a later accept does not fail on a hash mismatch; a failed fill cleans up after itself without masking the original error (NF-2026-02294).
- The task reconciler reports its memory high-water mark per scan phase (`phase_rss_peak_bytes`, scan start/end RSS and a short phase history in `task_reconciler_status.json`), so a periodic memory peak can be traced to the phase that causes it (NF-2026-02382).

## [0.13.11] - 2026-11-23

0.13.10 was tagged but not published: its CI failed on Python 3.14 in a test that counted process-wide threads. 0.13.11 carries all of 0.13.10 (and 0.13.9) plus the fix below.

### Fixed

- Thread-leak tests compare the threads the measured call started, by identity, instead of `threading.active_count()`; an unrelated thread exiting during the call no longer fails them on Python 3.14 (NF-2026-02377).
- The manager seat and the Source Graph self-check keep repository-wide read authority, so worker read scoping does not refuse their dot-path reads (NF-2026-02375).

## [0.13.10] - 2026-11-23

0.13.9 was cut but not published: on a long-running Linux host its MCP server still peaked at 5–6.9 GB under review traffic, and a set of review-chain and worker-supervisor defects measured on the same host were fixed first. 0.13.10 carries all of 0.13.9 plus these fixes.

### Fixed

- Linux server memory, correction: the 0.13.9 entry overstated its fix. Capping glibc arenas removed the per-thread arena growth, but accept/reject/reviewer bursts still drove the server to 5–6.9 GB. The remaining causes are fixed: card evidence, rework predecessors and events no longer persist the full-repository `tree_baseline` (existing rows are folded) (NF-2026-02350), and card-table scans stream rows instead of materializing every `card_json` at once (NF-2026-02351).
- Reviewer packets byte-bound the `prior_review` section, so a packet no longer grows with every rework round (NF-2026-02353); `review_packet` honours `max_bytes` and `citation_drift` splits rows outside allowed_writes (NF-2026-02361); `agent_task_status(detail=summary)` folds every evidence body and Source Graph `diff` pages stay within their byte cap (NF-2026-02362).
- Skill/recipe mining runs off the accept path and skips an unchanged result, so an accept reply no longer waits on it (NF-2026-02366).
- Validation `pytest -n` is capped by the observed cores and available memory with headroom, never taken from argv unchecked (NF-2026-02369).
- Windows: ctypes `Structure` classes are defined once at module scope; per-call classes leaked through the ctypes pointer-type cache (NF-2026-02348).
- Reviewer candidate-overlay replies carry freshness for new, unindexed and large files, and large hunks are readable in pages, so a reviewer no longer returns `reviewer_could_not_inspect` on a big or new file (NF-2026-02356).
- A reviewer successor route that cannot start falls back to a route that starts, instead of parking the lens.
- A required reviewer lens counts only a reviewer that ran: a never-launched or failed reviewer is not coverage, and transient or credential failures relaunch on the same route (NF-2026-02277).
- A queued reviewer re-checks that its target is still the current review request before it starts; a stale one finalizes as superseded, and a reject cancels queued reviewers (NF-2026-02357).
- System quality reviewer cards are created without a live manager identity when they name a resolvable review target, so reconciler-driven reviewers stop failing with `manager_identity_required` (NF-2026-02372).
- The review-ready quality gate inherits the canonical repository policy when a sparse candidate does not change it (NF-2026-02344).
- `review_queue` lists every review card and names the real manager; `agent_task_status` never returns `state: null` (NF-2026-02358).
- `reject_review(relaunch=true)` at the reject depth cap continues the capped card and launches its successor in the same call (NF-2026-02368).
- The supervisor deadline is stall-gated: a worker still producing output is never killed by the wall clock; only a worker idle for the stall window past the deadline times out (NF-2026-02354).
- A timeout or `worker_failed` terminal records the measured workspace delta and required-output presence, and the launch reply names the timeout policy (NF-2026-02373).
- An admission-queued launch replies `ok: true` with its queue position and what it waits for, instead of reading as a failure (NF-2026-02367).
- A worker's Source Graph sees its own new and untracked files and reads all repository source; writes stay limited to allowed_writes (NF-2026-02363).
- An environment skip in a candidate-changed test file routes to the accept-time host stage instead of a deterministic lane replay (NF-2026-02374), and a canonical test that self-skips in the AppContainer lane no longer leaves a card permanently `validation_failed` (NF-2026-02371).
- Linux validation sandbox: every landlock validation launch gets the `/dev/shm` SemLock rule (NF-2026-02355), and the full-snapshot validation lane works under Landlock, with a failure reason naming step, errno and path (NF-2026-02364).
- Semantic edit apply preserves the edited file's permission bits even where chmod is forbidden (NF-2026-02365).
- Manager Chat (claude_cli) serves the manager MCP profile, so the seat has bootstrap, Source Graph, session and review/accept/reject tools and can close review callbacks (NF-2026-02352).
- Dashboard startup: a fresh reader does not recompute the cost ledger and history series when their inputs are unchanged (NF-2026-02346), never waits on Claude/Codex CLI readiness probes (NF-2026-02338), resumes transcript usage parsing from its cache (NF-2026-02142), reads only the payloads its decision and outcome queries use (NF-2026-02339), shares the in-flight Windows launch preflight (NF-2026-02340) and precompiles a new runtime generation beside the reader (NF-2026-02345).
- Dashboard: the late reply of a timed-out no-retry full snapshot is painted instead of dropped (NF-2026-02349).
- The SDLC attribution walk is bounded by the pass deadline and resumes across passes (NF-2026-02342).
- `release_cut` narrows host tests on base-matching map digests instead of always falling back to the full suite (NF-2026-02335), and its narrowing base accepts only `vMAJOR.MINOR.PATCH` tags (NF-2026-02343).
- Three load-flaky Windows host tests are deterministic (NF-2026-02337).

## [0.13.9] - 2026-11-22

0.13.6, 0.13.7 and 0.13.8 were tagged but never published: GitHub's `ubuntu-latest` runner moved to Ubuntu 26.04, where bubblewrap is usable, so Linux CI switched from the landlock sandbox to bubblewrap and each release hit a different bubblewrap gap. 0.13.9 carries all of 0.13.6–0.13.8 plus these fixes.

### Fixed

- Linux server memory: the MCP server no longer grows to many gigabytes on glibc hosts. Tool calls run on a thread pool, and glibc kept every thread's freed memory in its own arena (measured: 16 threads, +130–160 MB per round, 92 → 789 MB, back to 100 MB after one `malloc_trim`). The stdlib server now caps glibc malloc arenas at 2 at startup (unless `MALLOC_ARENA_MAX` is set), schedules a coalescing heap trim after every request (a trim requested inside the rate-limit window is deferred, never dropped), and the dashboard reader trims after each reply (NF-2026-02273).
- Doctor (`aiworkhub_doctor_diagnose heap_census=true`): the heap census totals untracked str/bytes/bytearray payloads per type (deduped by id, bounded) and names the containers holding the most payload bytes; on Linux the native-memory section reports `VmRSS`, `VmSwap`, `RssAnon` and glibc `mallinfo2()` so a large server process can be attributed to Python objects, the C allocator or swap (NF-2026-02331).
- Doctor heap census: the owners of the largest objects come from one pass over the module/class/function namespace dicts recorded during the walk instead of one `gc.get_referrers` heap walk per object, which froze a long-lived process with a large heap for 45+ minutes (NF-2026-02334).
- Bubblewrap worker sandbox: the coordinator Python runtime (`sys.prefix` and `sys.base_prefix`) is published at its identity paths whenever the worker MCP package root is bound, so the AIWorkHub worker MCP server starts inside bubblewrap on hosts whose Python lives outside `/usr` (venv, toolcache, bundled runtime); before, every non-validation worker failed `execvp` with ENOENT and ran without AIWorkHub tools (NF-2026-02332).
- Validation-sandbox tests on Linux hosts with bubblewrap but no landlock: manual-workspace fixtures get the worktree `.git` marker bubblewrap binds, and the cd-prefix tests accept the bubblewrap `/workspace` view of the working directory (NF-2026-02333).
- Release CI: the timestamp-broker end-to-end test runs its scripts by worktree-relative path, so the bubblewrap sandbox (which mounts a private `/tmp` and sees the worktree only at its sandbox path) can find them; this was the 0.13.8 Linux CI and Release failure (NF-2026-02330).
- Windows: stopping a child process tree no longer prints taskkill's "SUCCESS" line into the caller's output, which could break the dashboard reader's replies to the Manager Chat view when it stopped a slow `opencode models` probe (NF-2026-02336).

## [0.13.8] - 2026-11-21

0.13.7 was tagged but never published: its Linux CI and Release failed on the bubblewrap validation sandbox (fixed below). 0.13.8 carries all of 0.13.6 and 0.13.7 plus these fixes.

### Fixed

- Manager Chat (claude_cli): user-role lines the Claude CLI injects (its own compaction summary, interrupt notices, hook output) no longer become `assistant_text`, so they never render as a manager reply or join the Context Graph turn text; a user line yields only its tool results (NF-2026-02329).
- Manager Chat (claude_cli): the CLI's `system`/`compact_boundary` line becomes a `provider_compacted` loop event, shown as a "Provider compacted context" marker; a completed turn that contains it rotates into a successor (reason `provider_compaction`) under the same stopped/empty/failure guards as a full context, instead of continuing on the CLI's lossy summary (NF-2026-02329).
- Sandbox (Linux): bubblewrap validation binds the coordinator interpreter's venv and base prefix read-only and refuses an interpreter outside them, including a `..` path that climbs out; this was the 0.13.7 Linux CI and Release failure (NF-2026-02327).
- Accept neighbour lane: the tests of changed non-Python and non-src paths (extension.js, scripts) are selected through the impact map's reads edges (NF-2026-02298).
- Terminal log retention: the process ledger is folded as a keep_fields projection instead of whole rows (NF-2026-02014).
- MCP surface contract: `skill_propose` is listed, a registry/profile parity test and a listed-count ratchet guard the surface, and deprecated aliases carry versioned since/remove_in metadata (NF-2026-01979).

## [0.13.7] - 2026-11-21

0.13.6 was tagged but never published: its Linux CI failed (see the CI entry below). 0.13.7 carries all of 0.13.6 plus these fixes.

### Fixed

- Manager Chat backends: a turn ends at the provider's terminal event instead of waiting for the CLI to close stdout; stop or drop kills the whole process tree; a provider error subtype is reported as an error, not a success.
- Manager Chat CLI backend: a stop that lands between send and the first stream read stops the turn before the CLI is launched; a non-zero exit that follows a late stdout close still replaces the clean end; a cancelled turn's process tree is never killed twice (NF-2026-02321).
- NeedFix: `needfix_transition` action `resolve_verified` with a readiness score, evidence or evidence refs writes them through the store instead of failing on the legacy forwarder (NF-2026-02322).
- Dashboard: the reader runs the `opencode models` probe as a polled child process instead of inline, so the 20.8 s probe no longer stalls the next snapshot every time its cache expires (NF-2026-02324).
- Dashboard: a snapshot reply that arrives after the soft budget is painted instead of dropped, and Retry on a live reader joins the in-flight snapshot instead of killing the reader; only a request past the hard cap marks the reader hung (NF-2026-02323). A full snapshot measured 17 s idle but 146 s under load against a 120 s budget, which is why "Dashboard snapshot delayed (dashboard_reader_timeout)" kept coming back.
- Dashboard: the identity panel sees a running Claude Code manager across processes (session descriptor plus pid liveness), so it shows ✓ Route / ✓ Callback instead of "! Route ! Callback"; a dead session never keeps a stale "available" (NF-2026-02325).
- CI: the timestamp-broker end-to-end test gives its hand-built worktree the `.git` marker the bubblewrap validation sandbox binds read-only, which unblocks Linux CI on the ubuntu-26.04 runner image (NF-2026-02320).

## [0.13.6] - 2026-11-21

### Fixed

- Manager Chat loop: a turn that ends with no reply, no tool event and no usage is an error, not a success, so a wake is never acknowledged for a callback the model never saw; a turn capped by the event limit closes its backend and leaves no orphaned turn; a Context Graph write that resolves another repository is skipped instead of failing the turn (NF-2026-02318).
- Manager Chat wakes: every finished card a chat launched reaches the session that launched it, even after a rework another session launched; a lane card no chat launched gets no duplicate chat copy; a wake queued behind a rotate records its own outcome.
- Manager Chat webview: busy/idle state, reply binding and the settling of typed messages stay correct across history replays, session switches and stops; a replayed drop never settles a message typed after it.
- Manager Chat send: the panel's per-send id travels through the host, the MCP tool and the service to the turn's `user_message` and to a stop's `queue_dropped` event, so two identical messages settle exactly and a stop marks exactly the sends it dropped.
- Manager Chat host: closing the panel or the editor tab no longer kills the turn that is running.
- Accept neighbour lane: an environment-skipped green neighbour row is evidence, not a failure (NF-2026-02319).
- Release cut: the WSL test tree is extracted on WSL-native ext4 (/tmp) (NF-2026-02315), and the full-suite host run records the test-impact map the next cut narrows with (NF-2026-02314).
- Dashboard: the snapshot reads storage readiness without the per-process PRAGMA (NF-2026-02317), and the first reader call after a (re)spawn gets a cold-start budget.

## [0.13.5] - 2026-11-17

### Fixed

- Hub mail discovery resends its UDP probe every 0.5 s until the deadline, so one lost datagram on a loaded host no longer returns zero hubs; this flake had failed the 0.13.4 push CI and blocked the GitHub Release (NF-2026-02316).

## [0.13.4] - 2026-11-17

### Fixed

- `task_amend_pending(cancel_live_launch=true)` cancels a claimed auto-rework and widens its allowed_writes in one call, so a rework the manager knows cannot pass no longer burns a full run (NF-2026-02311).
- `task_amend_pending` decides on the live launch, not launch history: a card back to pending after a reject or supersede is amendable (NF-2026-02283).
- A manager correction may fix a failure the manager measured itself (`manager_measured`), not only a reviewer finding (NF-2026-02304).
- Validation auto-rework holds for the manager when the fix needs a path outside allowed_writes instead of returning a doomed rework (NF-2026-02306).
- A rework reviewer is never narrowed to the rework hunks when the earlier delta is unreviewed (NF-2026-02305).
- An environment-skipped pytest validation is not counted green (NF-2026-02307); a reviewer that never read the candidate overlay is not counted as verified (NF-2026-02308).
- A late finalize never voids an already-decided request (NF-2026-01680).
- The ninja named-pipe classifier no longer hides a real pytest failure (NF-2026-02310); test fixture repos no longer leak worktree registrations into the canonical repo (NF-2026-02309).
- `needfix_convert` no longer auto-fills the cheapest runner on a tied ranking (NF-2026-02302); `reroute_launch_identity` accepts `worker_id` or `execution_runner` (NF-2026-02303); the dashboard snapshot timeout names the dashboard reader (NF-2026-02301).

### Changed

- Validation lanes of the same base share one ccache, so C/C++ validations stop recompiling from cold (NF-2026-02097).

## [0.13.3] - 2026-11-16

### Fixed

- Accept revalidation no longer counts canonical files that leaked byte-identical into a retained review worktree as a scope violation (NF-2026-02290).
- A vscode_lm worker re-grounds after a stale-coordinates semantic-edit refusal instead of retrying the same edit (NF-2026-02288).
- The reconciler bounds its sdlc_sync attribution phase so one pass cannot hold the scan (NF-2026-02203).
- Declared quality checks support `!`negated path patterns (NF-2026-02244).

### Changed

- Required reviewer lenses run in parallel instead of one after another (NF-2026-02292).
- The VS Code dashboard runs in its own dashboard-only process, isolated from the MCP server, and the last `aiworkhub_dashboard_*` tools leave the manager MCP surface (NF-2026-02287, NF-2026-02291).
- The doctor heap census reports native memory: SQLite memory used/highwater and live connections (NF-2026-02289).

## [0.13.2] - 2026-11-16

### Fixed

- A finalizer that died mid-finalization ends the request explicitly and the manager can cancel a finalizing request (NF-2026-02275).
- Declared quality checks always run with the canonical toolchain root (NF-2026-02284).
- A validation command with no output and no CPU progress is ended by a stall watchdog instead of hanging the card (NF-2026-02269).
- The dispose-time finding reproduction deadline drops from 600 s to 120 s and records its timeout cause (NF-2026-02243).

### Changed

- Worker prompts bound the project context to 8 KiB (1 KiB on rework, development rules always carried verbatim) instead of resending the whole bundle (NF-2026-02285).
- Repo-wide Source Graph bodygrep scans tracked source first (NF-2026-02281), and the dashboard snapshot moves provider probes off the hot path.
- `doctor_diagnose` reports a bounded live-heap census of the MCP server for the memory-growth investigation.
- The release cut runs the test-impact selection since the last release tag (NF-2026-02220).

## [0.13.1] - 2026-11-14

### Fixed

- Opening a task in the dashboard no longer hangs on "Loading task": the host answers the detail request with an error payload on a failed call, a timeout or an MCP client rebind, and the detail call gets its own 60 s timeout (NF-2026-02272).
- Flutter validation in the AppContainer sandbox no longer hangs: the Flutter startup lock is skipped and pub gets a writable in-sandbox cache (NF-2026-02268).

### Changed

- The MCP tool surface is measured by an inventory and shrunk by folding overlapping tools (NF-2026-02270).
- New `scripts/server_memory_profile.py` diagnostic records per-step RSS/peak, top tracemalloc allocators and repeat growth of the MCP server (NF-2026-02134).

## [0.13.0] - 2026-11-14

### Fixed

- Quality reviewer launches no longer time out in a repository with many untracked files: the read-only reviewer workspace overlays the tracked canonical delta plus only the untracked paths the review names, records how many it left out, and names its materialize phase in launch progress (NF-2026-02267).

### Changed

- The dashboard snapshot halves its memory peak (201 MB to 100 MB, retained 69 MB to 19 MB): the cost ledger indexes process events projected to the fields its readers touch and streams the newest window by offsets (NF-2026-02266).
- Claude workers receive only the built-in tools their card needs (`--tools`) and no slash-command skills, cutting the per-turn tool catalogue (NF-2026-02264).
- A failed opencode model probe is cached for its TTL, so a dashboard snapshot no longer re-probes it every build (NF-2026-02265).

## [0.12.99] - 2026-11-14

### Fixed

- The callback watcher no longer exits immediately forever on a cancelled request that stays in a seed batch (NF-2026-02261).
- `callback_wait` lists a review-ready card delivered to another origin under `other_origin` again (NF-2026-02262), and hides other-origin blocked cards by default (NF-2026-02255).
- An accept in-flight marker held by a live foreign server process is reported with its holder pid and age in accept preview and status (NF-2026-02263).
- VS Code LM workers are not stopped early by `source_graph_no_progress`, and a rejected card can be rerouted (NF-2026-02246).
- A finalize cleanup PermissionError no longer destroys a live candidate worktree (NF-2026-02250).
- `detail=evidence` replies of `task_show` and `agent_task_status` are bounded (NF-2026-02256).
- Liveness names the host-validation phase instead of `child_alive=false` (NF-2026-02259).
- Reviewer launch admission helpers moved out of `process_launcher.py` under the module size ratchet (NF-2026-02260).
- Accept-time neighbour tests always include repository contract tests (NF-2026-02245).
- `task_amend_pending` can change the runner of an unlaunched card (NF-2026-02252).
- Flutter/Dart toolchains start inside Windows AppContainer (NF-2026-02249), and non-Python cards get a full validation tree (NF-2026-02251, NF-2026-02258).
- A `validation_environment` reject stops the auto-replay loop (NF-2026-02253, NF-2026-02254).
- A deferred quality-reviewer launch keeps its adapter (NF-2026-02248); the review packet cap counts paths, not bytes (NF-2026-02247); the route risk signal matches whole path tokens.

## [0.12.98] - 2026-11-13

### Added

- Linux workers get declared read roots through Landlock (read-only rules on the worker and validation rulesets), a card `deny_read` glob list that is enforced mechanically on both Landlock and Windows AppContainer, an optional repository `workspace_prepare` hook that runs once per worktree outside the worker sandbox, and a `sandbox_visibility` receipt in the review packet (NF-2026-02238).
- Cards can materialize extra paths by glob, or ask for a full checkout, for the worker, validation and reproduction trees (NF-2026-02237).
- Source Graph extracts Dart structure lexically: classes, mixins, extensions, enums, functions and imports.
- NeedFix rows carry a work state with a per-state count breakdown, the dashboard list groups and filters by it, and a "likely fixed" detector lists open rows whose scope files changed after they were filed.
- The cost ledger prices the manager seat's Claude Code session usage and adds it to the grand total.
- Manager tools: amend a pending card before it is launched, and accept a reviewed candidate together with a small manager correction of confirmed findings (NF-2026-02241).
- A hub host validation stage runs a card's `host_commands` and `host_sweep` shards on a full candidate tree in the background before accept, joins declared generated files back into the sealed candidate, queues CPU-heavy work through a FIFO resource, and reports the result in the review packet (NF-2026-02240).

### Changed

- Review packets carry a deterministic distillation of each validation output (final counts, failing node ids, repository frames and assertion lines), falling back to the raw tail whenever the digest cannot account for the summary.
- Accept-time neighbour tests use the test-impact selector when its map is fresh; the selector now covers fixtures, conftest files, data files, deleted lines and new test files.
- A capped-continuation successor card carries its predecessor's last reject reason, and a quality-reviewer relaunch reuses the existing pending reviewer card.
- The GitHub README and the extension README describe the current product (NF-2026-02242).

### Fixed

- The Linux Landlock worker can create multiprocessing semaphores (`/dev/shm` rule) (NF-2026-02239).
- VS Code LM forced staging corrects an invalid-JSON reply instead of failing the run (NF-2026-02233).
- `claude_cli` launch survives a slow `claude auth status` probe; manager identity stamping uses a cheap storage readiness read.
- The toolchain version probe runs inside the repository temp root (NF-2026-02044), and the release cut's WSL tree is a git repository before its tests run.

## [0.12.97] - 2026-11-11

### Changed

- A manager-verified NeedFix resolves in one call from any open status (captured, triaged, accepted, task_planned or task_created) with its evidence inline, and the staleness sweep covers every open row, not only captured ones (NF-2026-01221).
- Creating a card whose title or objective names an active NeedFix in prose is refused (`needfix_named_not_declared`) unless the card declares it on a whole `Resolves:` or `Refs:` line, so a fix can no longer close work the ledger never hears about.

## [0.12.96] - 2026-11-10

### Changed

- Worker Live Output renders as a chat for Claude, Codex and OpenCode workers: the webview translates provider lines with a port of the manager loop translator and renders them with the manager console's row builders, oldest first, under a runner/model label; a line no translator knows keeps its compact timeline row (NF-2026-02222). A valid provider event never renders as "Unparsed provider line", and host-path redaction no longer corrupts JSON (NF-2026-02221).
- One read-only manager tool answers what happened to a request, without ad-hoc log reading (NF-2026-02176).
- An infrastructure reject replays the retained candidate automatically, with no model run (NF-2026-02189), and `aiworkhub_task_reject_review` with `relaunch=true` launches the rework retry in the same call (NF-2026-02167).
- Accept validates outside the promotion lock against a pinned canonical HEAD (NF-2026-02026).
- Every required reviewer lens launches or names why it did not, and an expired credential fails over to another adapter (NF-2026-02107). A VS Code LM credential refusal is sealed and read on every editor-hosted adapter, so an expired token takes the route out of ranking (NF-2026-02143).
- Workers get their skills back: a long step no longer drops the only clean skill, and the negative-evidence gate matches the measured accept rate (NF-2026-02177).
- Test impact: a stdlib per-test execution recorder (pytest plugin) and a changed-lines test selector (NF-2026-02054). Launch preflight shares the import-closure memos across the validation rows of one launch (NF-2026-00630).
- SDLC phases are measurable: accept evidence records its start, and host validation slot wait counts as validation instead of `finalize_other` (NF-2026-02214, NF-2026-02215).
- The NeedFix chain closes declared records with the accepted card and only reports a named-only one (NF-2026-02204); blocked and failed-archived cards no longer hide the problem, and old blocked cards leave the queue (NF-2026-02200).
- `scripts/release_cut.py` reruns the failed nodes alone, once, before a test failure stops the cut (NF-2026-02196), and a stopped cut ends the whole process tree it started (NF-2026-02208).
- Tracked code, `eval/` and `data/` carry no local host paths, logins or other project names, and a guard keeps them out (NF-2026-02033, NF-2026-01061).

### Fixed

- The dashboard recovers by itself after an extension-host stall: MCP request timeouts tolerate timer lag, dead request frames leave the serialized write queue, the runtime retention scan runs off the host thread, and a probe traces host event-loop stalls (NF-2026-02223).
- Manager Chat Stop reliably ends the turn, with no lost stop before spawn or during bind and no handoff after a stop (NF-2026-02197); the composer shows Stop with a Stopping state, and paste works from anywhere in the chat (NF-2026-02198).
- A `vscode_lm` worker that is making progress is no longer killed in forced staging (NF-2026-02217), and VS Code LM validation runs under the host OS sandbox instead of in the editor-host process (NF-2026-00410).
- A reviewer report over 16 KiB lands in the audit ledger, and a truly oversized one asks for a shorter report (NF-2026-02218).
- A non-pytest validation failure counts as pre-existing when its normalized tail equals the base run's (NF-2026-02207). A multi-file `node --test` row runs one process per file in the AppContainer lane (NF-2026-02206).
- Validation-only replay refuses a base-drift conflict instead of losing the candidate (NF-2026-02210), and `recover_blocked_rework` lets `allowed_writes_amendment` widen scope on a card with a retained terminal candidate (NF-2026-02209).
- The finalization neighbour base check runs for a metadata card without `allowed_writes` (NF-2026-02213); two stale test fixtures follow the code they check (NF-2026-02212, NF-2026-02216).
- The test-impact recorder detects Windows through the platform boundary, and the Live Output and validation-replay tests follow the chat order and the validation sandbox (NF-2026-02224, NF-2026-02225); the host-path guard scans the files on disk when `git ls-files` answers empty from an extracted archive (NF-2026-02228).

## [0.12.95] - 2026-11-09

### Changed

- Manager Chat transcript and controls. Rows are reconciled by key, so nothing shifts while a turn streams, and consecutive tool calls are grouped under one row (NF-2026-02182). Tool titles and bodies are readable, thinking starts collapsed, markdown renders in full, and nothing overflows horizontally (NF-2026-02183). Assistant text uses the full width, a finished turn no longer shows as running, and task rows take one line (NF-2026-02187). The header is compact, Stop sits in the composer, and a status strip and provider banner replace the old chrome (NF-2026-01978). Queued sends are visible, a handoff shows one row pair, Thought timing is truthful, and the duplicate Thinking row and the clipped reasoning select are gone (NF-2026-02188).
- Source Graph stays small. An incremental build compacts its staged copy when at least a quarter of its pages are free (NF-2026-02127), and scratch overlay directories are no longer indexed, while built-in Read can still reach them (NF-2026-02190).
- The storage janitor reclaims the base pins of blocked cards and sweeps finished manager overlays (NF-2026-02191). On glibc, freed heap returns to the OS after heavy operations; elsewhere this is a no-op (NF-2026-02169).
- Accept reuses the recorded full-snapshot validation when HEAD moved only outside the validation closure (NF-2026-02062). The neighbour lane pins the MCP schema-freeze contract gates when a candidate changes an MCP tool surface module (NF-2026-02162).
- An MCP tool refusal names every missing required argument and the accepted names in one message (NF-2026-02173). `needfix_show` and the NeedFix transition tool accept a bounded list of ids (NF-2026-02174).
- The SDLC phase timeline reads real evidence paths, so pipeline speed is measurable (NF-2026-02172). A census counts reviewer findings and reject reasons by category, with the mechanically detectable share (NF-2026-02170, RM-00086 phase 0).
- `scripts/release_cut.py` takes `--wsl-python`, applies the `/mnt` rule in the read-only WSL preflight, and names the ledger line in its recovery hint (NF-2026-02160).

### Fixed

- A manager turn stops on stalled output instead of a fixed one-hour limit (NF-2026-01916). A turn that died on a login or usage limit no longer rotates the session on its context threshold (NF-2026-01915).
- The neighbour base-red comparison builds the base workspace when the card names tests absent on HEAD (NF-2026-02185).
- Finding dispose runs the manager reproducer only for dismissals, not for confirmed findings (NF-2026-02184).
- A reject after a failed accept is classified from the accept failure's structured evidence instead of always `candidate_code` (NF-2026-02171).
- A sealed accepted row outranks a lost claim at finalize (NF-2026-02186).
- A plain-file base-drift conflict on rework relaunch gets a worker resolution path instead of a dead end (NF-2026-02165).
- Launch derivation skips a `vscode_lm` adapter that already failed the card, on a repeated validation failure or a `vscode_lm`-only staging failure (NF-2026-02159).
- Linux C++ validation trusts g++ and clang++, offers the toolchain-registry remedy on every lane, and gives a head advisory at card creation (NF-2026-02164). Toolchain refusals name the token and the `toolchains.json` remedy (NF-2026-02166).
- Tool guard rule R8 allows built-in Read of raster images in the session's own `.scratch` directory (NF-2026-02181).

## [0.12.94] - 2026-11-08

### Changed

- Fewer manager tokens per card. Review callbacks carry a compact review digest, so the manager decides without a separate status/show/packet round trip (NF-2026-02151). `aiworkhub_agent_task_status` and `aiworkhub_task_show` default to a ~2 KB brief lifecycle view (NF-2026-02153). The manager ToolSearch select line covers the measured working set and rides the compact reminder (NF-2026-02149). A NeedFix converts to a card in one call: an explicit-scope plan auto-promotes, and preview plus commit no longer needs a digest round trip (NF-2026-02150).
- The accept neighbour lane runs the impacted test nodes (the test functions that call a changed function, at most two call hops away) instead of whole related test files; anything it cannot attribute falls back to the file-level selection (NF-2026-02102).
- `scripts/release_cut.py` runs the whole release cut as one ordered run (version, changelog and README checks, bump, host suite, VSIX package, release commit, WSL suite from a git archive, receipt, tag, optional push) and stops at the first failing step (NF-2026-02152).

### Fixed

- Linux: a Landlock-sandboxed worker can run cmake, ninja and the linker in its own temp directory. chmod-family syscalls under the worker temp root are brokered through seccomp user notification instead of being denied (NF-2026-02155).
- Cards whose validation needs a native toolchain or a shell (cmake, make, nmake, ninja, cargo, npm, bash, ...) are no longer auto-routed to the VS Code LM adapters, which cannot run them; they fall through to the CLI adapter (NF-2026-02087).
- The known-bug-pattern gate blocks only on findings the candidate introduces; findings already present in the canonical tree are reported, not blocking (NF-2026-02157). `cpp.literal_divide_zero` no longer matches non-zero literals such as `0.25f` (NF-2026-02156).
- `request.json` has one shared size bound, enforced when the file is written; every reader uses it instead of its own hand-written 1-2 MiB cap (NF-2026-02154).
- `bodygrep`: cached files no longer consume the scan file cap, and a target that is not a repository path is refused instead of returning a silent zero-hit (NF-2026-01918).
- `task_create` emits each routing warning once per runner per server process, and an objective's mention of a `read_first` path or a non-repository path is no longer a scope warning (NF-2026-01955).

## [0.12.93] - 2026-11-07

### Fixed

- The dashboard no longer shows "Dashboard snapshot delayed (mcp_request_timeout)" every few minutes. The work-card decision counts grouped on an expression that read `card_json`, so SQLite's GROUP BY sorter copied every decision row's whole card (avg 72 KB, 447 MB in all) into a temp b-tree: 5-8 s on every 30 s snapshot, 82 s once under load. The population is now computed once in a materialized CTE and the small result is grouped: 0.06 s, identical rows (NF-2026-02140). A cold dashboard child's first snapshot drops from 40-55 s to about 2 s for the summary and 5 s for the full view (NF-2026-02078).
- A delayed dashboard snapshot is shown under its own heading, "Dashboard snapshot delayed", instead of "MCP connection unavailable"; the MCP connection itself is fine in that case (NF-2026-02141).
- Auto-rework stops with `no_progress` when a relaunched candidate is byte-identical to the one that just failed, instead of relaunching the same bytes again (NF-2026-02129).
- Tool descriptions and the manager bootstrap contract name only tools that exist on the same MCP profile, for example `aiworkhub_repo_current` instead of the nonexistent `aiworkhub_repository_current` (NF-2026-02138).
- The manager `tools/list` has 15 fewer entries (115 with writes on): manager-loop control (`aiworkhub_manager_loop_start/ensure/restore/discard/new/send/close`), `aiworkhub_vscode_lm_worker_tool`, the legacy lifecycle tools `aiworkhub_task_mark_review`, `aiworkhub_task_mark_done` and `aiworkhub_task_export_jsonl`, and the legacy `aiworkhub_cli_adapter_report_readonly`, `aiworkhub_launch_queue_evaluate_readonly`, `aiworkhub_task_queue_request` and `aiworkhub_manager_sdlc_case_for_task` are no longer listed; each stays callable by its exact name (NF-2026-02139).
- Tool descriptions name only tools listed on the same profile with writes on and with writes off, and each member of a near-duplicate group (review, status, health, NeedFix, Roadmap) says which sibling to use instead (NF-2026-02144).
- The background callback watcher (`python -m aiworkhub.manager_callback_watch`) runs the seed-eligible card scan at most once per 30 s instead of on every 2 s poll, so an idle watcher no longer decodes review cards continuously (NF-2026-02111).
- The b905_v7 dependency holds-table replay test samples its reference time before reconcile, so it no longer fails under full-suite load (NF-2026-02137).

## [0.12.92] - 2026-11-07

### Fixed

- Linux and macOS: a read-only open of the task database no longer drops the process's own SQLite locks. A plain `open()`/`close()` of the live database or its `-wal`/`-shm` file released every POSIX lock the process held, so another connection could checkpoint and delete the WAL under a live one. That is the intermittent `disk I/O error`, the 0-byte `-wal` and the spurious `canonical_schema_incomplete` reported from a Linux host (NF-2026-02130).
- A task-database storage error is reported as `canonical_db_unavailable:<SQLITE_*>` with the real SQLite error name; it is not cached and is retried, instead of being reported as `canonical_schema_incomplete`. The card-scoped write guard says `card_scoped_task_lookup_failed` (transient, with the error detail) when the lookup itself failed, instead of `card_scoped_task_unresolved` (NF-2026-02131).
- `aiworkhub_doctor_diagnose` lists the processes that hold the task database open (`task_db_holders`: pid, role, runtime generation and a command line with secret values masked), read from Linux `/proc` (NF-2026-02133).
- Task-database compaction runs `VACUUM` with `temp_store=FILE`, so the database copy is built on disk instead of in server memory (NF-2026-02132).
- Source Graph maps a byte offset to its line number in O(log n) from a cached line index instead of rescanning the file for every match (NF-2026-02126).

## [0.12.91] - 2026-11-06

### Fixed

- The extension test for a fresh MCP start after a terminal stop holds the fresh start until the stopped one settles, so it no longer fails on the Linux and macOS CI runners. That failure kept the 0.12.90 tag from getting a GitHub release, so 0.12.91 ships the 0.12.90 runtime unchanged: every 0.12.90 change in [CHANGELOG.md](https://github.com/shrec/AIWorkHub/blob/main/CHANGELOG.md) (less memory, one MCP server per owner, the GitHub #33 fixes) is in this release (NF-2026-02125).

## [0.12.90] - 2026-11-06

### Changed

- `task_plan_snapshot`, the dashboard task-card window and the workforce catalog read a narrow SQLite projection of each card (every column plus only the card fields they use) instead of decoding every whole card. Measured on a 3,436-card store: one read peaks at 164 MB working set in 3.7 s instead of 1,486 MB in 10.6 s (NF-2026-02114).
- `needfix_list` derives each page from narrow rows instead of holding every task card and every NeedFix row in memory; one call peaked near 1 GB before (NF-2026-02112).
- The VS Code extension keeps exactly one live MCP server per owner across restarts and reaps it on dispose, and the launcher starts the base interpreter instead of a venv redirector, so a host no longer accumulates 2-3 servers per window plus one per chat (NF-2026-02113).
- A cold latest-by-request read of the process ledger uses a persisted, validated checkpoint of the immutable rotated archives instead of replaying all history, and the storage janitor's reconcile and GC share one read: 0.55 s instead of 12.6 s on the real ledger (NF-2026-02116).
- The reconciler's attribution pass builds its accepted-card catalog from a narrow accepted-receipt projection of the accepted cards only, instead of decoding up to 5,000 whole cards: on the real store one pass peaks at 91 MB working set instead of 1,500 MB and leaves 51 MB resident instead of 514 MB (NF-2026-02118).

### Fixed

- An isolated-reconcile test no longer asserts a 5 ms wall-clock ceiling that failed on the macOS CI runner and blocked the 0.12.89 release (NF-2026-02117).
- The build-lane serialization test forces the two runs to overlap instead of assuming they do, so it no longer fails on a loaded machine (NF-2026-02119).
- The lifecycle source-guard tests read a wider window, so the new teardown comments no longer push the guarded calls out of range (NF-2026-02120).
- A built-in Manager turn on the `codex_cli` backend starts again: the generated Codex `config.toml` now names the MCP server's `command`, without which Codex refused the table with "invalid transport in mcp_servers.AIWorkHub" (GitHub #33, NF-2026-02121).
- The callback docs describe delivery per client after the Codex mux retirement. The built-in Manager and Claude Code are woken automatically; a Codex VS Code sidebar chat is inbox-only, and its `route_pending` / `codex_thread_id_not_observed` state is expected, not a broken install (GitHub #33, NF-2026-02122).

## [0.12.89] - 2026-11-06

### Added

- An auto-accept lane accepts clean low- and medium-risk candidates (every gate green, zero reviewer defects) without a manager turn; it is a per-host opt-in through the gitignored `.aiworkhub/config/auto_accept.json` and is off by default. A reviewer that spawns child processes now stays live (NF-2026-02103).
- A direct Claude Code manager cannot end a turn while review cards wait for it or its workers run without a callback watcher; the Stop hook names the cards and the exact watcher command (NF-2026-02110).

### Changed

- The task store compacts finished cards' evidence in a bounded, receipt-verified pass with incremental vacuum, and folds review and accept event payloads at write time, so the database stops growing with every card.
- `aiworkhub_agent_retry_finalization` enqueues the retry and returns a receipt instead of blocking the MCP call.
- Automatic validation rework no longer counts toward the manager's reject depth (NF-2026-02082).
- A reviewer lens refused by its provider fails over to the next ranked provider instead of stalling the card.
- The phase timeline attributes review and finalize time to measured phases (NF-2026-02105), and the review packet, accept preview and accept show the base commit's CI status (NF-2026-02080).
- `task_show detail=full` replies are bounded, with large folds spilled to files (NF-2026-02093).
- Neighbour tests already red on canonical HEAD are excused, and in-repo pytest basetemp roots count as neutral.
- Validation children run with UTF-8, and rework feedback carries the failing test-case headers.

### Fixed

- Dispose-time finding reproduction runs under a shared deadline, so a long probe no longer holds the MCP call past the client's timeout (NF-2026-02095).
- A deferred review wake is released when its review chain is dead and the callback watcher sees it (NF-2026-02109), and `callback_wait` no longer lists dead entries as waiting for review (NF-2026-01939).
- Source Graph `refresh_now` no longer reports success on a stale index (NF-2026-02081).
- The tool guard decides whether a file is indexed by its extension (NF-2026-02088).
- Task create refuses scope paths inside a nested repository (NF-2026-02090).
- A provider "402 insufficient balance" reply is classified as a billing stop, not a crash (NF-2026-02085).
- Reviewer text-submit salvage uses only the final call's own arguments (NF-2026-02100).
- The semantic edit apply receipt reports the true `before_sha256` (NF-2026-02092).
- Worker sparse seeds include native build files (NF-2026-02079), and the dead-seat scratch janitor hands a previous manager session's scratch off correctly (NF-2026-02089).

## [0.12.88] - 2026-11-05

### Changed

- The full dashboard snapshot caches provider and executable probes instead of re-running them on every call (NF-2026-02066), the summary snapshot no longer pays a `PRAGMA quick_check` on every read (NF-2026-02065), and the cost ledger reads tasks in one batch instead of one query per task (NF-2026-02067).
- The reconciler's sdlc_sync attribution pass runs under a time budget instead of unbounded inside the MCP server (NF-2026-02068).
- Finalization reuses the worker's verified full-snapshot validation instead of re-running it (NF-2026-02052).
- Accept reuses neighbour tests that already ran at finalization, and one load-sensitive neighbour failure is re-run once before it fails the accept (NF-2026-02069, NF-2026-02070).
- Seed import-closure probes are memoised and parses are cached by content hash (NF-2026-02072).
- A NeedFix added by a verified manager converts in one call (NF-2026-02071), and the conversion preview ranks the runner at the risk tier the card will derive and over the merged conversion card (NF-2026-02074, NF-2026-02075).
- Finding reproduction runs the base side only when the candidate side failed, and both sides run on a complete tree (NF-2026-02076, NF-2026-02077).

### Fixed

- The stdlib MCP backend, which the extension runs in production, now sends `notifications/progress` heartbeats while a long tool such as `aiworkhub_agent_accept_review` runs, so the client's idle timeout no longer aborts a long accept (NF-2026-02055).
- A terminal reject reports the request and reason it judged instead of a stale disposition (NF-2026-02073).

## [0.12.87] - 2026-11-05

### Changed

- The manager identity probe reuses a short-lived Windows process-tree snapshot instead of taking a new one on every call (NF-2026-02058).
- The storage observability scan runs single-flight per repository instead of independently in every MCP server process every 300 seconds (NF-2026-02060).
- `get_task` no longer opens a separate read-only connection for a schema-readiness check on every call (NF-2026-02059).
- `needfix_preview_convert` fills a missing runner/topic, coerces a string `acceptance` and drops stray `action`/`task_id` keys, reporting each normalization. `agent_task_status`, `review_packet` and `accept_preview` resolve a `task_id` alone to the card's current request, `task_reject_review` accepts `request_id` as an identity assertion, and `task_supersede` accepts `successor_task_id` (NF-2026-01920, NF-2026-01940).

### Fixed

- Closed requests' worktrees and homes are reclaimed instead of accumulating: log retention keeps a request's metadata while its workspace still exists, the janitor reclaims a disposed workspace whose metadata is already gone, and review-orchestrator side-event rows no longer erase a request's lifecycle state (NF-2026-02063).
- Two reviewer lenses launched in parallel no longer both fail on the registry lock (NF-2026-02046).

## [0.12.86] - 2026-11-04

### Changed

- The MCP server answers `tools/list` from a per-tool input schema cache built without executing deferred implementation modules, and the startup cleanup sweep waits for the first `tools/list` (at most 60 seconds) and stops with the server, so a reconnect under host load gets its tool list quickly (NF-2026-02053).
- Reconciler and review drain verify a review chain's actions once per row digest instead of on every pass (NF-2026-02057).
- The dashboard cost ledger no longer re-parses every live Claude Code transcript on each polled snapshot (NF-2026-02056).

### Fixed

- A Source Graph incremental build no longer runs for hours in quadratic cross-file edge resolution: import matching is normalized and cached, and the pass is bounded by a stall watchdog and a wall-clock cap that abort with a recorded reason (NF-2026-02061).

## [0.12.85] - 2026-11-03

### Added

- A read-only NeedFix staleness sweep proposes a disposition with evidence for every captured NeedFix row (NF-2026-01990).
- `review_packet` returns one decision packet per candidate with prefilled accept, dispose and reject calls, and covers several ready candidates in one call (NF-2026-01925).
- A manager correction may cite a manager-measured evidence file (`manager:<repo-relative path>@<sha256>` under `.scratch/` or `.aiworkhub/runtime/`) instead of a reviewer finding; the accept receipt records it as `manager_evidence` (NF-2026-01935).
- A builtin structural check runs on changed MSBuild project files (NF-2026-02000).
- A manager seat stamps its `.scratch/<session_id>` with an owner manifest, and the janitor reclaims it 2 hours after the seat's process is provably dead; live and unknown owners keep the 48-hour rule (NF-2026-02029).

### Changed

- Nothing outside the repository: temp, sandbox temp, caches and leases live under the repository-owned runtime root and are cleaned up, and the extension's Python preflight stderr capture no longer uses the system temp directory (NF-2026-02004, NF-2026-02018).
- A failing declared validation returns to the same worker automatically, once per failure signature; a validation that also fails on the base commit is classified as environment instead of being reworked (NF-2026-01922, NF-2026-01923).
- A blocked card with a known operational failure relaunches unattended under a finite budget (NF-2026-01926).
- `reject_review` and `recover_blocked_rework` can replace or remove a declared validation instead of only appending to it (NF-2026-01984).
- The Codex callback mux is retired: activation no longer installs the mux launcher, PATH shim or native launcher, and a `chatgpt.cliExecutable` that still points at an AIWorkHub mux is restored (RM-2026-00082).
- MCP server import defers implementation modules (197 modules executed at import down to 44) (NF-2026-01988).
- Source Graph incremental refresh re-resolves only the changed files, their importers and the affected names in the C/C++, import and call resolvers (NF-2026-02011, NF-2026-02021).
- Single-key ledger lookups scan one key instead of cold-folding the whole process ledger (cold lookup 23.66 s to 2.89 s), and the sealed-field lookup folds a small cached seal projection (NF-2026-02013, NF-2026-02009).
- One reconciler `sdlc_sync` pass stops at a wall-clock budget, names its running part and resumes the same window on the next pass (NF-2026-02019).
- A worker Source Graph call that blocks returns a typed `source_graph_timeout` with its phase after 120 seconds instead of hanging the worker (NF-2026-02012).
- Source Graph discovery modes leave out `.scratch` include-root copies unless the request targets `.scratch` (NF-2026-02027).

### Fixed

- A risk tier the manager declares at card creation is an upward-only floor at review_ready and at accept, so a card declared high keeps its security reviewer even when its changed paths alone derive medium (NF-2026-02045).
- A foreign-owned worktree or runtime root override is ignored with a warning in favour of the repository's own root; an unknown owner or a root that resolves outside the repository is still refused (NF-2026-02032).
- A launched card's review callback stays in its live owner's lane and carries its request id (NF-2026-02015).
- A timed-out accept names the promotion lock's holder, a refused reviewer launch names its request, card, target and adapter, and a lost reservation hand-off re-snapshots outside the registry lock (NF-2026-02006, NF-2026-01993, NF-2026-02022).
- The worker supervisor classifies output that lands after its last heartbeat before writing the terminal status (NF-2026-02024).
- Stateless review-orchestrator rows never become the lifecycle tail of a review-ready candidate (NF-2026-02010).
- The retry cost ledger attributes legacy `reject_review` rows without a request id by event order (NF-2026-01989).
- Launch honours the card's `identity_reroute` adapter and model, and a `continue_capped` successor launches with its predecessor's candidate (NF-2026-01948, NF-2026-01961).
- An owner's uncommitted canonical edit never becomes a worker change or an auto-commit (NF-2026-01997).
- An archived dependency is satisfied or refused by name, and a blocked failed card can be closed (NF-2026-01999).
- A reviewer probe reproduction is one command line the validation tokenizer accepts, and a reproduction is judged by what it read, not by unrelated canonical churn (NF-2026-01985, NF-2026-01953).
- A terminal retry of never-rejected carried bytes is not refused as `rework_no_delta`, and a reject to archived closes learning out against the reviewed launch (NF-2026-01952, NF-2026-01972).
- Validation: `pip --user` console scripts keep working under the redirected HOME, paths created by an earlier validation step are not unwinnable, a spawn failure carries a typed reason and the exact `toolchains.json` remedy, and a `validation_environment` failure names its replay recovery (NF-2026-01969, NF-2026-01974, NF-2026-01936, NF-2026-01971).
- `agent_task_status` carries a bounded `first_failure` block for a failed validation, and a timed-out quality check keeps its captured output (NF-2026-01975, NF-2026-01986).
- Semantic edit keeps the file's line ending and its executable bit, checks one anchor in place on a multi-line range, and relocates a range shifted by an earlier apply in the same file (NF-2026-01958, NF-2026-01970, NF-2026-01976).
- `promotion_conflict` names the conflicting path with expected, observed and candidate sha256 (NF-2026-01960).
- Source Graph: body and file reads of a stale file serve the current bytes, ranked modes see the whole repository instead of the first 4000 symbols, JSX component usage is recorded as call edges, `.inc` files index as C/C++, a gitignored changed path is indexable in the candidate overlay, worker targets drop `read_first` line ranges, and `stop_daemon` waits for the build thread to exit (NF-2026-01963, NF-2026-01992, NF-2026-01982, NF-2026-02001, NF-2026-01973, NF-2026-01987).
- The janitor reclaims Source Graph base pins and candidate overlays of terminal requests (NF-2026-01931).
- The `builtin:syntax` gate parses JSX-dialect `.js`, `.jsx` and `.tsx` files with the tree-sitter grammar (NF-2026-01981).
- A large-file review packet ranks the changed-hunk neighbourhood and records truncation as sampling (NF-2026-01994).
- The accept neighbour lane always runs the path-loading and ratchet tests of a changed module, and a card that writes `agent_tool_instructions.py` gets every policy-derived artifact in its allowed writes (NF-2026-01947, NF-2026-01946).
- `dispatcher_health` reports a polling Claude manager inbox as ok and expires a stale callback backlog with an audit event; `doctor_diagnose` reports a timed-out probe as slow (NF-2026-01962, NF-2026-01967).
- A NeedFix resolve refusal points to `resolve_verified` and the `Resolves:` trailer (NF-2026-01964).
- The vscode_lm forced-stage refusal names its reason, and progress on any missing output resets its budget (NF-2026-01980).
- Manager Chat echoes the typed message immediately; OpenCode discovery lists owner-config custom provider models; task hygiene archives failed quality-reviewer children; the `docs_change` template matches `read_first` entries with a line range (NF-2026-01977, NF-2026-01534, NF-2026-01949, NF-2026-01956).
- Tests that failed under full-suite parallel load are deterministic: Source Graph LSP, daemon lifecycle, dashboard snapshot, cleanup single-flight, startup race and usage tests (NF-2026-01240, NF-2026-01382, NF-2026-01943, NF-2026-01422, NF-2026-01410, NF-2026-01219, NF-2026-01872, NF-2026-01983).
- An MCP stdio frame probe records every frame written after initialize, to find what makes a client tear the server down (NF-2026-01951).

## [0.12.84] - 2026-11-02

### Changed

- WorkHub Mail is temporarily switched off in this release: the LAN listener never starts (`start_listener` and `listener_action("start")` answer `hub_mail_disabled_in_release`), and `ensure_listener` stops a listener an earlier version left running. Listener status and stop keep working (NF-2026-01913).

### Added

- The security reviewer lens carries a fixed checklist: path traversal and normalization, subprocess argument injection, secrets in logs or receipts, and route/tool authorization (RM-2026-00083).
- A top-level `tools/` file with an `aiworkhub-tool` header is seeded as a versioned `project.<id>` recipe whose version carries the file's sha256; batch files are refused and a run refuses a tool whose bytes changed since the scan. Ships `pyrun`, `json_get`, `sqlite_peek` and `script_census` (NF-2026-01427).
- Semantic edit can create a new file (`scripts/manager_semantic_edit.py --create` and the worker semantic-edit MCP tools), so no seat needs the built-in Write for it (NF-2026-01928).
- Scratch lives in the repository: `.scratch/<session_id>/` is git-ignored, indexed by Source Graph through `include_roots`, and created or edited only with the AIWorkHub create/semantic-edit tools (the tool guard denies built-in Read/Edit/Write there, rule R8). Storage retention prunes a session folder after 48 h, and a worker's scratch never enters its sealed `changed_paths` (NF-2026-01928).
- A reviewer can now attach a runnable reproduction to a finding (`pytest:<test node>` or `probe:<python source>`). When a manager disposes that finding, AIWorkHub runs it in the validation sandbox on the candidate and on its base and stores a signed receipt with the decision. Only a failing test, or a probe's failed assertion or explicit exit 1, counts as a failure; any other probe error makes the run inconclusive. A finding that reproduces can be dismissed only when the manager cites the task contract, a confirmed one is recorded as reproduced, and a low or medium finding that does not reproduce (or already failed before the change) may be dismissed on that receipt alone; high and critical findings keep their existing rules (RM-2026-00083).

### Fixed

- `aiworkhub_manager_recipe_seed_canonical` is listed on the manager tool surface, so a Claude Code manager can install the canonical recipes (NF-2026-01909).
- A capped-continuation successor consumes the inherited sealed delta instead of failing the launch identity checks (NF-2026-01908).
- Accept verifies a sealed file deletion instead of refusing it as `changed_path_invalid`; a deletion never satisfies a required output (NF-2026-01885).
- Production-surface risk markers skip test paths, so a tests-only diff is no longer escalated to a high tier and a reviewer pair (NF-2026-01883).
- The sparse validation worktree seeds `tool_guard_hook.py`, so guarded validations no longer fail with `FileNotFoundError` (NF-2026-01886).
- `validation_exec_scratch_unavailable` is a named terminal-failure class instead of `unclassified` or `auth_forbidden` (NF-2026-01871).
- `needfix_preview_convert` and `needfix_convert` refuse a reserved reviewer topic and a forbidden path that contradicts the card's writes, outputs or text, as task creation already did (NF-2026-01910, NF-2026-01790).
- The callback dispatcher reports a healthy idle state when no manager is selected (NF-2026-01811).
- A registry-lock timeout names its holder (pid, label, time held), and a reviewer spawn retries lock contention (NF-2026-01911).
- Read-only review projections (`lifecycle_counts`, `drain_projection`) no longer hold the task-queue write lease, and `write_lease_timeout` is a named terminal-failure class (NF-2026-01912).
- Windows AppContainer sandbox drive letters exist only inside a private logon session opened for the worker; the owner's session no longer gets an X:/Y:/Z: drive for every repository a worker runs in (NF-2026-01154).
- Restoring a manager chat after a window reload attaches read-only: it no longer reopens a retired chat or renews the seat lease; only an explicit continue, send or bind does (NF-2026-01914).
- An `unexpected_arguments` refusal names the tool's accepted parameters and a did-you-mean, and two measured parameter aliases are mapped (NF-2026-01919).
- `aiworkhub_manager_bootstrap` returns one ToolSearch `select:` line for the manager's standard tool set (NF-2026-01921).
- The process-event latest-by-request projection fits its cache bound again, so it is served from cache instead of rebuilt on every call (NF-2026-01929).
- SDLC first-pass acceptance counts every rework, supersede and relaunch, not only reject events (NF-2026-01927).
- The Claude Code tool guard decides "indexed" with the same `index_admits` predicate as Source Graph, so an `include_roots` policy no longer makes the guard deny a Read that Source Graph cannot serve, or allow one it indexes (NF-2026-01928).
- The Source Graph startup-recovery race test waits a 120 s hang guard instead of 10 s, so a loaded host no longer fails it (NF-2026-01941).
- The `changed_paths` manifest fallback subtracts the `workspace_baseline` the way the git path does, so a file present before the worker started is no longer sealed as its change; the foreign-worktree-root guard accepts a scratch repository under `.aiworkhub/temp` (NF-2026-01930, NF-2026-01942).
- Launch metadata persists `dependency_materialized_inputs`, so finalize skips a dependency output the dependency never produced instead of failing the card on that phantom input (NF-2026-01945).

## [0.12.83] - 2026-11-01

### Added

- `python -m aiworkhub.manager_callback_watch` peeks at pending worker callbacks without claiming them and exits when one is waiting, so a direct-chat manager wakes on callbacks instead of blocking in `aiworkhub_claude_callback_wait` (NF-2026-01892).
- Host-wide heavy-run slots under `~/.aiworkhub/host-slots`: detached recipe runs and worker validation batches each hold one of a core-derived number of slots, wait a bounded time for one, and run unslotted (recorded as `host_slot_wait`) when the wait times out or the directory is unusable (NF-2026-01893, NF-2026-01904).

### Fixed

- Recipe memory budget: a child that survives a refused allocation is no longer a limit hit, the POSIX budget is clamped to the inherited hard `RLIMIT_AS`, and `max_memory_mb: 0` takes the host share instead of refusing the spawn (NF-2026-01897).
- The callback watcher polls through a short-lived read-only connection and never holds the task-queue write lease; `WriteLeaseTimeout` names the holder pid and call site (NF-2026-01903, NF-2026-01898).
- A pid-null reviewer reservation whose lease expired and whose preparation stopped no longer counts as a live lens (NF-2026-01899).
- The `task_show` summary folds a `validation_failed` card to at most 4 KB of what the manager needs (NF-2026-01891).
- Citation drift resolves `path::Qual.name` symbol citations, and Source Graph `body` resolves ambiguous, dotted and path-scoped names (NF-2026-01894, NF-2026-01888).
- xdist replay maps `union2_*` sandbox worktree paths onto the workspace root before the exists check (NF-2026-01896).
- `needfix_preview_convert` refuses chained validation commands, as convert and launch already did (NF-2026-01895).
- Worktrees no longer report live-seeded `.gitignore` edits as changes (NF-2026-01889).
- The test suite no longer leaks real Hub Mail listeners (NF-2026-01890).
- On Linux, stopping a Hub Mail listener this process spawned reaps it first, so an exited listener no longer reports `listener_stop_failed` (NF-2026-01906).
- The process-event projection cache is bounded by retained bytes (64 MiB), not only by entry count (NF-2026-00679).
- The AppContainer key-length test asserts the fail-closed DACL refusal instead of failing the accept neighbour lane (NF-2026-01905).

## [0.12.82] - 2026-10-31

### Changed

- The manager MCP tool list has 129 tools instead of 181: 50 manager tools that no session called are no longer listed but stay callable by exact name, and `aiworkhub_manager_task_archive` / `aiworkhub_manager_task_supersede` are aliases of the canonical `aiworkhub_task_archive` / `aiworkhub_task_supersede` (NF-2026-01690).
- The accept gate binds a manager-declared recipe run to the exact candidate (`accept_task_id` / `accept_request_id` on `aiworkhub_manager_recipe_run`) and reuses a detached recipe run instead of running it again; the recipe run timeout ceiling is 7200 s (NF-2026-01835).

### Fixed

- Manager Chat route-gate polls skip the `task_health` scan, so a poll stays under the 20 s MCP timeout (NF-2026-01880).
- The accept neighbour lane selects only pytest-collected test files (`test_*.py`, `*_test.py`); the dead legacy allowlist smoke tests are removed (NF-2026-01884).
- Validation-lane worktree-storage fixtures are built without git clone/push/fetch, and a guard test keeps local git transport out of them (NF-2026-01876).

## [0.12.81] - 2026-10-31

### Changed

- Worker Source Graph `mode="file"` on a file changed in a rework returns one compact context: no per-entity rows and no stale base-version copy of the same path, so a rework file read no longer costs about 4.5 times the file size (NF-2026-01882).
- The profile, preflight and health MCP tools (`task_health`, `dispatcher_health`, `doctor_diagnose`, `source_graph_health`, `quality_profile`, `session_token_profile`, `suite_profile`, `quality_run_checks`, `environment_preflight`) say when to use each one and which sibling to use instead; a ratchet test keeps the number of tools without usage guidance from growing (NF-2026-01881).

### Fixed

- `continue_capped` supersede creates the successor of a card made through the audited custom-template escape (every NeedFix conversion) instead of failing with `template_expanded_contract_mismatch`: the successor re-derives the escape from the copied contract rather than copying the predecessor's provenance (NF-2026-01878).
- The Manager Chat send queue is height-bounded and scrolls, so a long pending send no longer covers the whole panel.
- The CAAS README correction no longer quotes the forbidden expansion, so its allowlist locator survives every "What's new" edit (NF-2026-01877).

## [0.12.80] - 2026-10-30

### Changed

- The worker project context fits AI Memory and KB rows whole, decoded from their nested JSON and with duplicate KB rows dropped, instead of cutting escaped JSON mid-row; a measured bundle went from 23,946 to 20,648 bytes (-14%).
- Worker usage records keep one usage sample per distinct provider snapshot (repeats are counted in `usage_samples_deduped`; totals and cost are unchanged) and add `tool_result_bytes_by_tool` (calls and result bytes per tool, at most 64 named buckets plus `other` and `unknown`) and a Claude `init_summary`, so input-token cost can be traced to the tools that produce it.

### Fixed

- `tests/test_windows_report_defects.py` builds its repository fixture without git transport, so it passes in the AppContainer validation lane, which cannot spawn `git-upload-pack`/`git-receive-pack` for a local path (NF-2026-01876; the lane limitation itself stays open).

## [0.12.79] - 2026-10-30

### Changed

- A worker `source_graph_query` during a rework reuses the prepared overlay view while the overlay files are unchanged instead of re-extracting every changed file on each call (8.1-11.6 s per call measured); a write racing the build is never cached (NF-2026-01875).

### Fixed

- Manager Chat measures the context ceiling from each conversation's own baseline, so a fresh conversation no longer rotates in a spiral, and a rotated session is never reopened (NF-2026-01873).
- The Manager Chat wake consumer parks on provider usage limits and auth failures instead of retrying every 5 minutes (NF-2026-01874).
- Manager Chat panel: polling survives repository-binding changes and errors (backoff and a 15 s watchdog); Stop, Rename, an ordered send queue with Sending rows, a cursor reset on `session_not_found`, draft persistence, Up/Down input history and scroll-to-latest work; switching repository disposes the previous manager loop; the unused task board is removed.

## [0.12.78] - 2026-10-30

### Added

- A sandboxed validation can run any compiler: a toolchain registry exposes registered compilers inside the AppContainer (NF-2026-01843), and a `lane:` validation command runs in a pinned container build lane (NF-2026-01842).
- A card may declare `read_roots` the worker AppContainer reads; they are validated at create and launch (NF-2026-01857).
- A validation command with role `suite_vs_base` passes when every failing test also fails on the candidate's base, including `python -P -m X` and schema mypy runs (NF-2026-01846, NF-2026-01868).
- A reject-depth-capped card continues as a successor card that inherits its sealed rework delta in one supersede call (NF-2026-01837).
- A launch whose writes overlap a live or review-ready candidate reports the overlap as a merge risk in its reply (NF-2026-01836).
- Source Graph `include_roots` indexes opted-in gitignored source trees (NF-2026-01862), and `body` resolves C++ `Class::method` and `Namespace::Class::method` (NF-2026-01861).
- Persisted recipes can run detached on the host: `run(detach=true)` returns a `run_id` and `run_status` polls it (NF-2026-01849).
- Doctor self-reports the answering server process: pid, RSS/peak/private bytes, Python heap blocks, runtime generation and superseded flag (NF-2026-01853).
- A reconciler scan records how long each phase took and shows the running phase while it scans (NF-2026-01866).

### Changed

- Capacity-refused launches wait in a reviewer-first admission queue instead of failing the card (NF-2026-01844), and review-ready recovery runs on its own short interval, so a long reconciler scan no longer delays reviewer launch (NF-2026-01870).
- Accept runs the changed modules' neighbour tests on the combined tree (NF-2026-01814), always runs the repository-invariant tests when a src module changed (NF-2026-01840), and refuses a candidate that grows a `src/aiworkhub` module past the module-size ratchet (NF-2026-01864).
- A base-drift rework reject gets its own infrastructure category, proven by git, and never counts toward the reject-depth cap (NF-2026-01832).
- A HIGH reviewer finding may be dismissed only with a contract citation; a CRITICAL one never (NF-2026-01838).
- An over-long card title is clipped at a word boundary with a `title_truncated` warning instead of refusing the create (NF-2026-01854).
- Callback wait drops stale callbacks for closed cards, names review_ready cards it cannot deliver (NF-2026-01859), and wakes on a new pre-claim launch blocker (NF-2026-01850).
- Validation rows carry a bounded pytest failure digest that survives packet tail drops (NF-2026-01848); evidence-mode `task_show`/`agent_task_status` dedupe repeated subtrees losslessly (NF-2026-01839); retry economics names a cause for every retry.

### Fixed

- Worker `validation_run` runs inside the AppContainer sandbox (NF-2026-01822).
- A worker supervisor leaves its MCP server's Windows job, so a window reload or session rotation no longer kills running workers (NF-2026-01094).
- Reviewer selection falls back to a soft-excluded route instead of parking every lens (NF-2026-01856); an unbindable advisory overbuild finding no longer sinks a whole quality review (NF-2026-01867); a rework that reverts an inherited path to canonical bytes can be quality-reviewed (NF-2026-01865).
- A manager correction can land a `validation_failed` candidate when the corrected bytes pass every declared validation (NF-2026-01845), and it is observed against the corrected bytes, not the sealed candidate (NF-2026-01869).
- Path-contract overlap matches a glob per segment, so a disjoint forbidden file no longer refuses the card (NF-2026-01860); a `required_outputs` glob is satisfied when at least one match changed (NF-2026-01834).
- The zero-delta tripwire enforces (NF-2026-01831), and the vscode_lm forced-stage trap credits worker-pair edits, so a mixed-path worker is not killed with 0 changes (NF-2026-01605).
- Bootstrap's `manager_verified` comes from the same identity check the write gates use (NF-2026-01817).
- The candidate overlay names the file and step that failed (NF-2026-01858); Source Graph `file` mode says why an exact path has no row and repo-wide `bodygrep` never ends on an empty truncated page (NF-2026-01851); the review_ready gate reports drifted `path:line` doc citations with a renumber replacement (NF-2026-01847).
- OpenCode MCP repair strips a runtime-generation `PYTHONPATH` from AIWorkHub-owned entries (NF-2026-01623).
- Test isolation: no test reads the live Manager Chat seat and `AIWORKHUB_METRIC` lines survive xdist (NF-2026-01813, NF-2026-01823, NF-2026-01841); the VS Code test harness tolerates a loaded Windows machine (NF-2026-01833); a host-dirty root `.gitignore` never enters the candidate delta (NF-2026-01852); MAX_PATH AppContainer tests skip inside the validation lane (NF-2026-01855).
- A quality-review candidate Source Graph prewarm fails with the first unindexable file instead of publishing a partial reviewer index; the container build lane no longer pulls `core` into a sparse validation closure, and the new toolchain modules use the platform facade.
- The Windows exec-scratch probe copy has a short name, so an AppContainer validation under a deep repository path no longer fails as `noexec` at MAX_PATH; the unclassified terminal label that hid it is NF-2026-01871.

## [0.12.77] - 2026-10-29

### Added

- WorkHub Mail pairs machines without typed codes: discovery finds machines on the LAN, `pair` sends a request over a commit/reveal handshake and both owners compare a 6-digit SAS, and the owner accepts or rejects it in VS Code (notification or the Hub Mail card) — a model never completes a pairing. The listener starts automatically; requests expire after 600 s, are capped at 8 and rate limited per source. The MCP surface is collapsed to send, inbox and peers (NF-2026-01818, NF-2026-01827).
- Accept records a system disposition for every reviewer finding the manager left undecided, so no finding stays open after an accept (NF-2026-01828).
- `aiworkhub_task_cost_ledger` retry economics break retry spend down by the previous attempt's terminal cause (NF-2026-01826).

### Changed

- Source Graph `bodygrep` keeps a bounded, generation-keyed file cache that never holds a file over 1 MiB, so a scan still keeps one raw buffer at a time (NF-2026-01820), and a ranged `file` read returns exactly the requested lines (NF-2026-01825).
- The plan snapshot summary folds `terminal_artifacts_excluded` to a digest (NF-2026-01821), and the reconciler's NeedFix closure pass reads only appended closure events (NF-2026-01819).
- SDLC outcome metrics serve sealed process-ledger segments from a persisted scan cache and resume the live segment from its last complete line; results match a cold scan (NF-2026-01829).
- `aiworkhub_task_usage_report` defaults to a bounded per-runner summary with the top 20 records (`full=True` returns the per-record report), and the manager workforce catalog omits workers that are neither enabled nor launch-eligible unless `include_disabled=True` (NF-2026-01830).

### Fixed

- Accept runs the declared validations at most once (NF-2026-01317).
- Stale candidate overlays are swept, so review diffs no longer leak disk (NF-2026-01824).
- Reviewer selection skips routes whose failure circuit is open (NF-2026-01588).
- The tool guard lets Read through for files git ignores (NF-2026-01737).
- Both `hub_mail_peers` tools are annotated as writes, not read-only.

## [0.12.76] - 2026-10-29

### Fixed

- A Claude Code chat whose MCP server runs under the stable launcher's supervisor keeps its Claude manager seat: the supervised server gets the supervisor's two extra Windows hops and steps over its parent on POSIX, so `task_create` and semantic edit no longer refuse with `manager_identity_required` / `manager_route_unverified` while bootstrap reports a verified manager. Only the server the supervisor marked gets the allowance, and the probe reports a `supervised` flag (NF-2026-01816).

## [0.12.75] - 2026-10-29

### Added

- Card creation: opt-in `apply_contract_advice` merges high-score testmap tests into the previewed plan (NF-2026-01791).
- The language-neutral `custom_validation` task template is discoverable, with a C++ (MSBuild/CTest) example (NF-2026-01806).
- Source Graph indexes MSBuild project files (`.vcxproj`, `.vcxproj.filters`, `.props`, `.targets`, `.csproj`) as XML (NF-2026-01807).
- An audited manager tool claims the callback lane for the verified manager (NF-2026-01802).

### Changed

- Codex is one provider: one manager-provider registry that includes `manager_chat`, no silent `codex` fallback, and accept records the verified manager identity (RM-2026-00082).
- The canonical tool-use policy and its host projections end with "Stop at manager review." instead of naming one vendor as the reviewer (RM-2026-00082).
- An unset `AIWORKHUB_MCP_SURFACE` serves the `manager` profile; contract freezes and the TDQS pin cover every profile (RM-2026-00078).
- `aiworkhub_router_known_repositories` is a callable-only, unlisted, deprecated alias of `aiworkhub_repo_list` on the manager profile (RM-2026-00078).
- Source Graph `health` and `refresh_now` MCP replies default to a summary projection; `detail="full"` returns the raw payload (NF-2026-01808).

### Fixed

- Reviewer prewarm and overlay focus work for C++ candidates and for candidates that delete files; every `quality_review_candidate_source_graph_empty` error names the path and the reason (NF-2026-01801).
- A Claude Code chat's MCP is never granted a Codex identity; bootstrap reports why the Claude route did not verify and ensures the inbox for every callback-capable route (RM-2026-00082).
- `doctor_diagnose` fails on a manager route mismatch or on route_pending cards (NF-2026-01802).
- `forbidden` bounds writes only: `read_first` and `immutable_inputs` inside a forbidden glob are no longer a contradictory path contract (NF-2026-01805).
- Dependency-derived `immutable_inputs` are optional at launch; a missing derived path no longer blocks it (NF-2026-01803).
- The `rework_no_delta` operational exemption follows a carried delta by content, and the replay pre-check checks the predecessor the recovery installs (NF-2026-01797).
- Validation replays a pytest command once without xdist when the failure is an xdist collection divergence on the worktree mount (NF-2026-01794).
- Roadmap completion and snapshot follow `superseded_by` to a finished successor (NF-2026-01799).
- A finished reviewer whose bridge home is gone reconciles as moot instead of staying `reconcile_pending` (NF-2026-01800).
- `worker_workspace.py` is back under the module-size ratchet: the Linux kernel ABI ctypes structures move to `linux_kernel_abi.py` (NF-2026-01810).

## [0.12.74] - 2026-10-28

0.12.73 was tagged but never published: its CI run failed on Python 3.14 in a Source Graph daemon test. 0.12.74 ships everything listed under 0.12.73 plus the fix below.

### Fixed

- The Source Graph daemon Windows writer-identity test patches the module the lazy `runtime_temp` import actually loads instead of a string target, so it no longer depends on which earlier test re-imported the package (NF-2026-01798).

## [0.12.73] - 2026-10-28

### Added

- MCP tool profiles: one declarative table says which tools the `manager`, `worker` and `dashboard` profiles list and which they accept only as calls. A call to a tool the active profile does not serve is refused with text naming the active profile and the profiles that expose it; a write-gated tool skipped while writes are off gets the generic refusal. The default surface is unchanged (RM-2026-00078).
- The dashboard's MCP child runs on the `dashboard` profile (`AIWORKHUB_MCP_SURFACE=dashboard`), and workspace repair resets a drifted client surface to `manager` (RM-2026-00078).
- WorkHub Mail: MCP startup restarts a listener the owner enabled, and confirm-gated dashboard tools (`aiworkhub_dashboard_hub_mail_listener`, `_pair_begin`, `_pair_complete`) start/stop the listener and pair machines (NF-2026-01783).
- Source Graph `mode=diff` is wired into the manager and worker `source_graph_query` tools (NF-2026-01789, RM-2026-00071).
- After a release cut the release watcher follows the exact commit's CI and Release runs, and it reports a WSL Python version mismatch (NF-2026-01784).
- CI lints the MCP tool surface with TDQS (tdqs.dev) and turns its report into NeedFix drafts (NF-2026-01787).
- Every MCP tool publishes ToolAnnotations (NF-2026-01788).
- Workforce rates publish the class basis each rate was measured on, and inconclusive outcomes no class can be attributed to are excluded.
- A golden-path lifecycle canary drives a card through the real stores end to end (NF-2026-00252).

### Changed

- Package and Marketplace metadata: a description that says what AIWorkHub does, more search keywords and classifiers, and the project site https://shrec.github.io/AIWorkHub/ as the PyPI homepage.

### Fixed

- `aiworkhub_task_reject_review` defers a reviewer cleanup OSError after the reject commit instead of raising it (NF-2026-01764).
- Windows AppContainer: the validation helper temp is measured on the sandbox-drive spelling the child sees (NF-2026-01796), and the exec scratch uses a short request leaf (NF-2026-01795).
- A reviewer that dies on a transport cancellation is retried on the next distinct route (NF-2026-01772).
- Every terminal substatus has a named cause class, with coverage pinned.
- Roadmap counts an accepted-then-archived card as finished, and its snapshot measures linked tasks that are missing (NF-2026-01793).
- The MCP tool-surface contract tests run in the package gate (NF-2026-01216).
- A validation amendment that cannot be won is refused before the append-only reject/recover write (NF-2026-01786).
- A reviewer finding can be re-disposed with a reason, and dispositions freeze after accept (NF-2026-01682).
- The unwired `workforce_admission` helper is removed; capacity admission is pinned in launch tests.

## [0.12.72] - 2026-10-28

0.12.71 was tagged but never published: its CI run failed on Python 3.14 in a WorkHub Mail test. 0.12.72 ships everything listed under 0.12.71 plus the fixes below.

### Fixed

- A WorkHub Mail inbox file nested past the JSON depth limit is quarantined under either reason Python reports for it, so the test passes on Python 3.14 (NF-2026-01779).
- Dependency autolaunch follows a superseded dependency's recorded successor chain, bounded and cycle-safe, to the first live card, so its dependents no longer wait forever on a card that was replaced (NF-2026-01776).
- Dependency autolaunch never counts a bare claim as a launch: a launch callable that only claims is refused before it claims, a result that proves no worker started has its claim released back to pending, and an episode the dead-process reconciler blocked as `launch_never_started` is retryable through `aiworkhub_task_retry_terminal` (NF-2026-01777).
- The audit ledger counts a line torn mid UTF-8 character as malformed instead of raising, so one torn line no longer fails the whole read (NF-2026-01691).
- Windows AppContainer: every sandbox drive push holds a session-local named mutex until its pop, and reconcile keeps a dead lease whose drive another live launch still stands on, so one launcher's cleanup never unmaps a drive another launch is using (NF-2026-01715).
- Dependency autolaunch launches a dependency-ready child through the real worker launcher the MCP server registers (claim plus spawn, under the card's runner and topic), instead of a bare claim that was always refused; with the launch gate closed nothing is claimed or spawned (NF-2026-01780).
- The README naming-correction locator follows the correction to its new line, so the CAAS scan no longer flags the README (NF-2026-01781).

## [0.12.71] - 2026-10-28

### Added

- WorkHub Mail: signed hub-to-hub mail between AIWorkHub runtimes. A local spool quarantines unsigned, malformed or unknown-sender mail, and the manager reads and sends it with `aiworkhub_manager_hub_mail_send`, `_inbox`, `_show` and `_archive` (RM-2026-00079).
- WorkHub Mail LAN transport: machines on one network pair with a one-time code, every request is signed with a per-peer HMAC key, and mail for an offline peer is stored and forwarded.
- The dashboard WorkHub Mail popup shows the inbox, quarantine, connected machines and listener status.
- `aiworkhub_agent_accept_review` commits exactly the promoted paths itself, with the card's `Resolves:` trailer and the configured `aiworkhub.commitTrailer` lines; unrelated dirty files are never swept in, and a refused commit is reported with a bounded stderr tail without undoing the accept.
- The `aiworkhub.operator.posix_replay` recipe runs the test suite on Linux through WSL against a committed ref, so POSIX-only tests are checked on Windows before a tag.
- A read-only reviewer that stays quiet gets one hedge attempt on a distinct route (NF-2026-00823).
- `aiworkhub_claude_callback_wait` with `watch_request_ids` watches those requests read-only when the Codex route or the Manager Chat seat owns the callback lane, replying with one compact row per request instead of a refusal; delivery stays with the owning route, and an unreadable ledger read never counts as a change (NF-2026-01769).

### Fixed

- Source Graph pages an oversized reply on UTF-8 character boundaries with a signed byte offset, so a page never splits a multi-byte character (NF-2026-01768).
- Recipe JSON is emitted as UTF-8 bytes, so a legacy console code page no longer breaks recipe output (NF-2026-01770).
- `aiworkhub_task_create` refuses `allowed_writes` that the launch's development rules would refuse, instead of creating a card that can never launch (NF-2026-01766).
- Under Landlock, a short private `TMPDIR` and a brokered socket `chmod` let the multiprocessing forkserver start on Python 3.14 (NF-2026-01767).
- A pid-null reviewer reservation whose recorded owner is proven dead is retired at once instead of waiting out its lease (NF-2026-01763).
- Repository-declared gitignored validation inputs (`.aiworkhub/validation_inputs.json`) are hydrated into worker and union2 trees; a match that escapes the repository or resolves into private state is refused (NF-2026-01396).
- A manager-dismissed `process_limit` finding stops counting the reviewer lens as blind (NF-2026-01762).
- A workforce reroute folds a discovered opencode `worker_id` onto its `execution_runner` (NF-2026-01761).
- A worker worktree root that another registered repository owns is refused (`worktree_root_foreign_repository`) instead of provisioning there, and a rework predecessor stranded under such a root relaunches from its verified sealed delta without its tree being read (NF-2026-01765).
- `process_launcher` sheds the reviewer caller-context builder into its own module and its size ratchet drops to 13,468 lines (NF-2026-01773).
- WorkHub Mail and the `posix_replay` recipe write files and detect the platform through `platform_io`, the single owner for both, instead of their own copies (NF-2026-01774).
- Under Landlock, the short private `TMPDIR` is minted once per validation batch, so every command of a `run_validations` batch shares one scratch tree and the batch removes it once (NF-2026-01775).

## [0.12.70] - 2026-10-27

### Added

- `aiworkhub_manager_source_graph_query` takes an optional `request_id`: queries read that review_ready candidate's sealed changed files composed over the canonical index, read-only; an unknown, not-ready or drifted request fails closed (NF-2026-01745).

### Changed

- The dashboard Semantic Edit dialog opens on the coverage rate with measured and unmeasured run counts, a six-stat grid and a per-runtime table; an all-zero runtime is dimmed and rows past 32 are captioned as truncated (NF-2026-01755).
- Managed instructions name `scripts/manager_semantic_edit.py` only in a repository that has it; a client repository is pointed at `aiworkhub_manager_semantic_edit_prepare`/`_apply` (NF-2026-01743).
- The rework-delta artifact block moved out of `worker_workspace.py` into `rework_delta_artifact.py`, and the quality-review source evidence builder moved out of `process_launcher.py` into `process_launcher_source_evidence.py`; the module size ratchet drops to 13924 lines (NF-2026-01757, NF-2026-01758).

### Fixed

- Semantic edit takes one anchor for both ends of a single-line range, and a refused multi-line anchor names the missing field (NF-2026-01743).
- Runtime temp GC keeps a deferred launch's directory while its supervisor is still pending; only a provably dead or recycled recorded process reclaims it (NF-2026-01738).
- Under Landlock, a validation command that needs a multiprocessing `SemLock` gets a rule beneath the real `/dev/shm`, and the SemLock preflight runs under that same ruleset (NF-2026-01740).
- Python quality-check rows resolve inside the Windows AppContainer lane, where directories above the granted interpreter cannot be inspected; a redirected path and batch wrappers still fail closed (NF-2026-01752).
- A zero-change operational death of the current claim, newer than an older review rejection, reroutes in place instead of being refused for a missing rejection receipt (NF-2026-01747).
- A repository root and its child map through one `subst` drive basis, so an in-repository child is no longer refused as `path_outside_repository` (NF-2026-01751).
- A quality reviewer launch requires the exact target request id of the target task; a prefix, unknown or wrong-task id is refused before any attempt is reserved (NF-2026-01748).
- `confirm_high_risk` is recorded as a manager confirmation, never as owner approval; a repository policy requiring owner approval is met only by the owner, and an unreadable policy fails closed (NF-2026-01742).
- Worker MCP tools advertise Gemini-portable `inputSchema`s on both server paths: `$ref` inlined, non-portable keys dropped, null branches collapsed, and two live unions on one node fail closed. Argument validation still uses the unprojected models (NF-2026-01750).
- Changed hunks past the reviewer segment cap fold into one truncated segment, so a large scattered diff no longer makes the reviewer refuse the whole source evidence row (NF-2026-01746).
- A successful predecessor whose changed files exceed the 8 MiB inline delta cap carries into rework through content-addressed sidecar blobs, stream-verified on recovery and failing closed on drift (NF-2026-01739).
- An opencode run that writes its tool calls as plain-text XML, with no structured tool part anywhere in the stream, is classified `provider_text_tool_call_protocol`, a transient route failure that allows a distinct-route retry (NF-2026-01749).

## [0.12.69] - 2026-10-27

### Added

- `roadmap_list` and `roadmap_snapshot` fold outcome and acceptance bodies to their identity (`bytes`, `length`, `sha256`) by default; `full=True` keeps the verbatim reply (NF-2026-01726).

### Changed

- An MCP tool result carries its JSON payload once, in text content, instead of also repeating it as `structuredContent`. Every manager and worker call puts half the bytes into context (NF-2026-00715).
- `seed_closure` memoizes import resolution and parsed ASTs for one closure walk. Re-resolving and re-parsing the same modules for every seed root cost 20-43 s per worker launch (NF-2026-00993).
- The dashboard reads each snapshot source once per refresh instead of once per panel. An idle refresh sends the section digests it holds and receives only the sections that changed; a digest miss or a malformed delta falls back to one full request (NF-2026-00633, NF-2026-01731).
- The completion inbox reads each status and topic bucket with one batch card read instead of one `taskctl show` per card (NF-2026-00632).
- The reconciler launches seeded reviewers before the finalized-workspace GC sweep, and the sweep parses the process ledger once instead of once per candidate (NF-2026-01730).
- The finalized-workspace GC sweep and the vscode_lm worker tool bridge moved out of `process_launcher.py` into their own modules (NF-2026-01729).

### Fixed

- Concurrent workforce catalog upserts serialize under an advisory file lock, so a later write no longer drops an earlier row (NF-2026-00503).
- Claude CLI workers get `MCP_TIMEOUT=120000`. A worker whose AIWorkHub MCP server failed at init and that made no edits is classified `worker_mcp_connect_failed`, a transient failure (NF-2026-01717).
- Dashboard NeedFix transitions, archive, purge and convert collect their reasons and confirmations in the extension host. VS Code webviews answered `window.confirm` and `window.prompt` with false or null, so every such action was a no-op (NF-2026-01467).
- An `owner_prompt` over the size cap is refused before the launch claim, so the card stays pending and unclaimed (NF-2026-01728).
- A rework successor merges against its predecessor's parent baseline when the canonical tree moved between the two launches (NF-2026-01452).
- `needfix_convert` skips a successor task id that an archived or finished card already holds, instead of failing with `task_terminal` on every retry (NF-2026-01727).
- Source Graph Python signatures keep defaults, varargs, keyword-only parameters, annotations and class keywords, so optional parameters no longer read as required (NF-2026-01402).
- A third launch of a contract already rejected twice as candidate code is refused (NF-2026-00638).
- `supersede --by` rebinds the linked NeedFix to the successor card (NF-2026-00871).
- A same-named test double no longer hides a symbol's production callers in Source Graph (NF-2026-00909).
- A typed no-new-lesson disposition closes a decision out for the learning gate (NF-2026-00899).
- The process-tree kill terminates the root and its descendants natively when the sandbox denies `taskkill`, and a rework delta read stays under the trusted containment root (NF-2026-01733, NF-2026-01734). The native fallback adopts a child only when the child was created no earlier than its recorded parent, so it never follows a recycled PID (NF-2026-01736).
- Combined-tree validation no longer re-materializes the rework predecessor, which failed accept with `combined_tree_unexpected_delta` (NF-2026-01735).
- A trusted, retryable task-queue claim contention before launch defers the launch instead of recording a terminal block (NF-2026-00804).
- The learning commit derives its repo area from the promoted paths for any repository layout, so it no longer fails with `learning_commit_repo_area_not_derivable` (NF-2026-01744).
- `review_packet` builds the packet for every `review_ready` card. While the manager-ready marker is still pending, the packet reports `manager_readiness="pending"` and lists the outstanding accept blockers instead of refusing with `manager_review_not_ready` (NF-2026-01741).

## [0.12.68] - 2026-10-27

### Added

- `aiworkhub_doctor_diagnose` runs the task, dispatcher and Source Graph health probes concurrently and returns one read-only `ok`/`problem`/`unavailable` verdict. The verdict lists each non-ok probe with a bounded excerpt and names the tool to call next. A probe still queued behind a hung one at the deadline is reported as `not_started`, not `timeout` (NF-2026-00881).
- AI Memory rows carry `created_at`/`updated_at`; older stores are migrated in place. The read-only `aiworkhub_manager_ai_memory_review` lists stale entries, key collisions and near-duplicates within a shared tag, with bounded scan size, compare count and output (NF-2026-00882).
- `reject_review(to="pending")` takes `read_first_amendment`: existing repo files, each with an optional `:N` or `:N-M` line suffix, appended with exact-string dedupe and an audited history entry. Reserved roots (`.git`, `.aiworkhub/runtime`) are refused on both the lexical and the resolved path (NF-2026-01440).
- Every supported adapter records whether it enforces the indexed-file Read/Write ban and how, or names the gap, and each launch record states it (NF-2026-01721).

### Changed

- No seat, the manager included, may use a built-in Read on an indexed file or a Write over an existing file. The tool guard no longer exempts a Read of up to 400 lines or a dissimilar or large Write. The generated policy text, CLAUDE.md, AGENTS.md, the Copilot instructions and GETTING_STARTED state the same rule: read through Source Graph `body`, a `file` START-END window or `bodygrep`, and edit through semantic edit (NF-2026-01719, NF-2026-01720).
- When the finalizer's combined-tree validation inputs match exactly, accept reuses those rows instead of rerunning the suite. Any doubt, and every manager correction, reruns the validations (NF-2026-01670).
- A single-page `source_graph_query` reply carries its payload as structured content and elides per-row fields equal to their universal default. `canonical_bytes` and `content_sha256` still cover the full payload (NF-2026-01448).
- SQLite temp B-trees stay in memory on every task-store connection. Disk spills were measured at about 1.9 TB/day of writes (NF-2026-00634).
- `needfix_list` folds each non-empty `description`, `evidence`, `scope` and `provenance` body to `{summarized, bytes, length, sha256}`, and `needfix_show` still returns it in full. A 60-row listing measured 175 KB, 74% of it bodies. `full=true` returns raw rows (NF-2026-01722).

### Fixed

- An opencode HTTP 402 `provider.quota` error is sealed as `provider_refused_balance_exhausted`, and the workforce catalog opens a circuit scoped to adapter and provider prefix. Sibling models on the same exhausted account are no longer routed to (NF-2026-01601).
- A vscode_lm GLM `code 1308` usage-limit refusal is classified as a recoverable quota refusal and its reset time is parsed. A stamp without a zone is read as UTC-12:00, the latest instant it can mean, so the route circuit stays open until the window has surely passed (NF-2026-01586).
- GLM, DeepSeek and OpenCode workers record a reasoning-effort receipt, so the Effort column fills for them too (NF-2026-01718).
- `agent_launch_task` accepts a workforce `worker_id` whose provider prefix has a hyphen, folding it with the same normalizer task creation uses (NF-2026-01572).
- `review_packet` shows the reviewers' sealed findings, each with its exact dispose id, and live per-lens state. Previously it read a verdict recorded before the reviewers ran and showed 0 findings while accept was blocked on them (NF-2026-01716).
- An auto-accepted reviewer attempt stays accepted when a supervisor finalization arrives before its card is archived (NF-2026-01706).
- Reroute treats a worktree that holds only crash `*.stackdump` files as absent and takes the sealed delta. GC reclaims such a husk once its card is disposed and its process is proven dead (NF-2026-01606).
- An oversized development-rules section is trimmed instead of failing the launch: it has a 16 KiB cap, and rule bodies are dropped largest-first. Only an ids-only overflow still refuses the launch (NF-2026-01535).
- A read-only card's runtime policy says it holds no validation tool instead of naming one its tool list denies (NF-2026-01570).
- A storage path is compared against the resolved repo root, so a subst or linked drive no longer refuses every path as `storage_registry_outside_repo` (NF-2026-01714).
- A timed-out trusted-tool `--version` probe is retried once with a 20 s timeout, so a cold first launch on a hosted Windows runner no longer records the tool as version-less (NF-2026-01713).
- Three flaky tests are fixed. The `msvcrt.locking` fakes count only the test's own fd (NF-2026-01707). The mux sideband deferral test waits on the observed child exit instead of a socket timeout, which cut its runtime from 79 s to about 8 s (NF-2026-01712). The child and LSP recovery timeouts scale with the core count (NF-2026-01710).

## [0.12.67] - 2026-10-26

### Added

- `reject_review(to="pending", allowed_writes_amendment=[...])` widens a rework card's `allowed_writes` add-only, so a scope gap found at review (a test that asserts the changed contract, a call site the card must wire) no longer makes every rework unwinnable. Paths go through `task_create`'s own rules and are refused when they contain `..`, are absolute, match `forbidden`, or lead into a reserved root (`.git`, `.aiworkhub/runtime`), including through a glob. Each amendment is recorded on the card (NF-2026-01641).
- `accept_review` and `reject_review` take an inline `lesson_candidate` or a `no_new_lesson_reason` token, so the decision closes its learning out in the same call. Contradictory input is refused before the decision runs, and a failed close-out never undoes a decision that already landed (NF-2026-01672).
- Every published MCP tool parameter carries a description from its docstring `Args` entry or `Field` hint, tool descriptions carry no trailing whitespace, and no property publishes an empty `examples` list. The invariants are locked on the in-process, write-gated and stdlib `tools/list` listings.
- A failed validation that matches a measured sandbox signature (`[WinError 1314]` in the Windows AppContainer lane, a filename-less SemLock `PermissionError` under landlock) is stamped on its row, and the finalizer attaches a one-call replay plan for the manager. Each failure must prove the signature in its own pytest block, the closing summary must list every failure it counts, and a signature counts only on the backend it was measured on. Nothing is ever run on the host automatically (NF-2026-01671).
- Read-only operator recipes `preflight_card_winnability`, `accept_readiness_bundle` and `blocked_queue_triage` (NF-2026-01700).
- The dashboard task list, in the browser and in VS Code, has an Effort column with the reasoning effort each worker actually runs at, or `—` when none was recorded (NF-2026-01698).
- LLM clients get a manager tool surface. The extension writes `AIWORKHUB_MCP_SURFACE=manager` into every LLM client config it registers. That surface hides the `aiworkhub_dashboard_*` tools only the dashboard webview calls, except `aiworkhub_dashboard_needfix_transition` and `aiworkhub_dashboard_snapshot`, which have no manager counterpart, and sends each tool result once as text instead of text plus `structuredContent`. Measured on the stdlib backend: `tools/list` drops from 217 tools and 249,979 bytes to 175 tools and 209,085 bytes, and a large call from 11,838 to 6,181 bytes. A hidden tool answers with the ordinary unknown-tool error; the webview's own MCP child and an unset value keep the full surface (NF-2026-01676).
- A dependency-ready pending card whose bound route has an open quota or auth circuit is moved through `reroute_launch_identity`, with every gate of a manual reroute, to the best-ranked available worker those gates accept, and then launched by the normal path. It moves at most once per circuit episode and never on a transient, `model_not_found`, half-open or closed circuit; with no capable route it stays pending with one `no_capable_route` blocker (NF-2026-01674).
- `recover_blocked_rework` takes `allowed_writes_amendment` with the same add-only path rules and refusal codes as `reject_review`; it is refused together with `validation_only_replay`, which keeps the exact sealed scope (NF-2026-01701).

### Changed

- Reasoning effort is tiered by difficulty and risk instead of always max. MAX is kept for a card the manager declares critical; bounded low/medium work runs at medium and standard work at high. A reviewer follows the card under review: MEDIUM by default, HIGH for the security lens, a high-risk target, or complex, security or architecture work. The Claude CLI and VS Code LM routes derive effort the same way (NF-2026-01697, NF-2026-01703).

### Fixed

- A rate, quota or session-limit refusal is recorded as `provider_account_limit`, so the reviewer successor skips every model on the exhausted adapter. A wall-clock reset such as "resets 2:40am (Asia/Tbilisi)" resolves to its next UTC instant (NF-2026-01684).
- `verify_audit_ledger` fails closed on malformed ledger lines. A line that is bad JSON, is not an object, has a foreign `schema_id` or lacks its hmac counts in `entries_malformed` and returns `audit_ledger_malformed_lines:<n>`; such lines are no longer skipped silently (NF-2026-00500).
- `validation_toolchain_authority_secret_unavailable` now names its cause: the key loader's reason, the OSError type/errno/winerror, or `key_absent` (NF-2026-01082).
- VS Code LM failure diagnostics stay within their 2048-character budget. The oldest turns are dropped first, so the newest evidence survives and the JSON stays parseable (NF-2026-01309).
- The combined-tree delta lists both the source and the destination of a staged rename (NF-2026-00499).
- `task_template_show` states the default mandatory changed outputs of `bugfix_with_regression`, `test_only` and `docs_change` and how to narrow them (NF-2026-01059).
- The stale storage snapshot test proves the read is non-blocking by event ordering instead of a 0.1 s timing bound that failed under full-suite load (NF-2026-01362).
- A `python -m aiworkhub.<module>` recipe such as `aiworkhub.operator.worktree_diff` now runs under the server's own interpreter, with this package on `PYTHONPATH`. It no longer dies with `ModuleNotFoundError` in a repository that does not install AIWorkHub. Every other recipe keeps the repository's interpreter (NF-2026-01693).
- `quality_reviewer_launch` no longer hands back a reviewer the manager archived. The next launch for that lens starts a fresh reviewer, so a wrong high finding no longer forces a rework of the whole card (NF-2026-01692).
- A retried attempt carries the failed attempt's retained in-scope changes instead of starting again from HEAD; an out-of-scope change is recorded and never carried (NF-2026-01662).
- Validation-only replay rebuilds a predecessor worktree that retention collected from its sealed rework delta, instead of refusing with `validation_only_replay_workspace_invalid` and paying for a worker relaunch (NF-2026-01655).
- `accept_review` runs once per request: a second call joins the running accept, status queries see it in flight, and MCP progress keeps the client from losing the receipt (NF-2026-01626).
- The reviewer packet carries the card's whole objective and acceptance instead of cutting them at 2000 characters (NF-2026-01593).
- Reviewer routing honors model disables and moves a lens off an adapter that could not inspect the candidate (NF-2026-01620).
- The AppContainer site shim names `asyncio` and `multiprocessing` pipes in the `\\.\pipe\LOCAL\` namespace, so an asyncio subprocess in the sandbox no longer fails with WinError 5 (NF-2026-01689), and its PermissionError fallback resolves a path that already carries the `\\?\` prefix (NF-2026-01702).
- A sandbox drive letter (`DefineDosDevice`) left behind by a crashed launcher is leased and reclaimed instead of leaking until sign-out; reclaim waits when the ownership scan is incomplete (NF-2026-01695).
- Source Graph `file` mode drops primitive-annotation and stdlib-import edges before the bounded edge slice (NF-2026-01699) and never silently drops a requested path: a path with spaces stays one path and truncation is judged by characters. VS Code LM reviewer file-mode reads count as progress (NF-2026-01704).
- The tool-policy sync rollback restores a missing host file by a no-clobber rename when the AppContainer denies the hard link, and its test now runs in that lane instead of being skipped (NF-2026-01628).
- The stdio schema freeze pins cover the new optional `reject_review` parameters. The concurrent stdio smoke now fingerprints schema shape without descriptions, like its two sibling freeze scripts.
- `reroute_launch_identity` accepts any adapter in the target runner's identity tuple, such as `vscode_lm` for a GLM runner, and records the catalog adapter on the card; an adapter outside the tuple is still refused (NF-2026-01602).
- `reroute_launch_identity` onto a Claude CLI route compares the catalog model through the launch's own model normalizer, so a catalog alias such as `sonnet` no longer refuses the reroute and the quota-circuit auto reroute can pick a Claude worker (NF-2026-01709).
- The Effort column shows the effort a worker actually runs at: the isolated launcher writes `reasoning_effort` into the running process event as well as the launch receipt (NF-2026-01711).
- `reroute_launch_identity` returns a lifecycle receipt (`card_sha256`/`card_bytes`, optional `include_card`) instead of the full card, which was about 55 KB (NF-2026-01688).
- A mid-run OAuth expiry that the Claude CLI reports as a status-less `authentication_failed` stream takes the single bounded auth retry instead of failing the attempt (NF-2026-01685).

## [0.12.66] - 2026-10-24

### Added

- `aiworkhub_worker_semantic_edit_apply` edits in one call: `file_path`, `start_line`, `end_line` and both exact anchor lines take the place of a prepared `target_id`, and a repeated call replays through the target it bound (NF-2026-01667).
- `needfix_preview_convert` and task creation return an advisory `contract_advice` report: the tests Source Graph relates to the card's production paths that no validation command names, which of them the card cannot write, and the `src/aiworkhub` files within 30 lines of the module-size ratchet (NF-2026-01669).
- `exit_preflight` asks only for the MCP calls the post-exit launch gate will still require; the coordinator seals the required and launch-credited tools into the worker contract packet at launch (NF-2026-01666).
- `task_stale_recovery_recommend` accepts `scope="blocked"`: one read-only recommendation per blocked card (archive, supersede, replay, relaunch or keep) with a one-sentence reason naming its evidence (NF-2026-01673).
- The manager loop also rotates once the last call's context reaches `rotate_at_tokens` (default 100k, `AIWORKHUB_MANAGER_ROTATE_AT_TOKENS`), so a 1M-token route no longer re-bills ~750k tokens every turn (NF-2026-01677).
- A Source Graph `file` query of `<start>-<end>` with an exact file target returns those lines plus a 20-line margin instead of the file head; reviewers read omitted hunks this way (NF-2026-01595).

### Fixed

- A build whose worktree retention rule a newer build has superseded never removes a worktree: the rule version lives in a max-only runtime marker raised on ledger writes and on sweeps over an existing ledger, and a read-only server writes none (NF-2026-01675).
- The canonical tree is back under its own development-rule and module-size ratchets.

## [0.12.65] - 2026-10-23

### Fixed

- A worker worktree is kept by both the finalized-workspace GC and the storage-retention reclaim plan until its card is finished, archived or superseded, or its NeedFix closes, so a worker that dies on restart, power loss, network drop, token expiry or a transient retry no longer loses its attempt (NF-2026-01661, NF-2026-01635).
- A transient-retry relaunch waits until the network is reachable and inherits the original launch's `timeout_seconds` instead of the 7200 s default (NF-2026-01663).
- Dashboard health and the compact snapshot send the manager identity block and re-send the contract prose only when `known_contract_sha256` differs (NF-2026-01664).
- A skill with a large accepted-use record is no longer blocked from activation by a resolved minority of negative evidence (NF-2026-01665).
- The stdlib MCP fallback's `tools/list` carries full tool descriptions, annotations and parameter descriptions, matching FastMCP (NF-2026-01642).

## [0.12.64] - 2026-10-23

### Added

- Every MCP tool publishes its parameter descriptions and tool annotations from its docstring, and every dashboard tool carries a TDQS-complete docstring.
- The AIWorkHub ecosystem poster is in the docs as SVG and 4K PNG.

### Fixed

- A `vscode_lm` worker is never ended by a fixed turn count: twelve consecutive turns without novel Source Graph evidence or a new validated stage force its endgame, a reviewer is forced to submit after three stalled turns, and a reviewer or worker that keeps finding new evidence is bounded only by cancellation, the deadline and the supervisor's wall clock (NF-2026-01632); the extension test teardown stops the exact module instance it bound (NF-2026-01657).
- `agent_launch_task` derives the adapter from the workforce catalog for a runner family with no adapter tuple, so `xai_grok-4.6` launches without an explicit `adapter_id` (NF-2026-01660).
- `needfix_preview_convert` and `needfix_convert` refuse a card whose `read_first` or `immutable_inputs` path does not exist, with the launcher's own reason, instead of creating a card that can never launch (NF-2026-01659).
- Kilo under the Windows AppContainer sandbox gets pre-created, granted XDG homes and `BUN_TMPDIR` (NF-2026-01649).
- `retry_finalization` refuses the host lane for CLI adapters before it authorizes the retry (NF-2026-01645), and a worker that is still finalizing is reported live, not dead (NF-2026-01647).
- Source Graph answers a `path:line` target with the enclosing symbol (NF-2026-01646), and the Claude Code tool guard treats review worktree mirrors as indexed source (NF-2026-01653).
- Worktree GC accepts the repository-owned worktree root (NF-2026-01651); the reconciler releases processing claims whose launch never started (NF-2026-01634); an orphan-returned NeedFix conversion counts as a durable reopen (NF-2026-01629); an enabled workforce row wins the runner over a disabled twin (NF-2026-01638); a glob in `allowed_writes` covers `required_outputs` on the `vscode_lm` bridge (NF-2026-01636); a learning commit accepts an auto-archived accepted card (NF-2026-01631).
- Sandboxed extension test runs and extension shutdown no longer hang (NF-2026-01644, NF-2026-01648, NF-2026-01650, NF-2026-01654), and launcher tests pin the workforce cap instead of reading host cores (NF-2026-01640).

## [0.12.63] - 2026-10-21

### Fixed

- A reviewer packet accepts any number of changed files: `changed_paths` is bounded at 4096 instead of the 64-row collection cap, so a large card no longer blocks its reviewer with `review_scope_changed_paths_overflow`; other scope collections stay capped at 64 and record a `scope-rows-truncated-<collection>` unknown with the exact dropped count (NF-2026-01633).
- A NeedFix left in `converting` with no conversion claim is released back to `accepted` by `recover_conversion_claim`, so it can be converted again or resolved (NF-2026-00522).

## [0.12.62] - 2026-10-21

### Added

- A Claude Code `PreToolUse` hook (`.claude/hooks/aiworkhub_tool_guard.py`) denies grep/rg/find/cat-style discovery of indexed source, a Read without a bounded range, an Edit of an existing repository file and a Write that keeps most of an existing file, and names the Source Graph or semantic-edit tool to use instead; `provider_tool_guards` installs it idempotently and denials are logged under `.aiworkhub/runtime/tool_guard/`.

### Fixed

- A read-only reviewer that automatic review already accepted and archived stays accepted when its own supervisor finalizes afterwards; the late finalization no longer buries the accepted row under `finalize_failed`, and spend for that attempt is still recorded (NF-2026-01625).
- A vanished review worktree is named `worktree_is_not_detached_and_isolated` in the terminal diagnostic instead of `finalize_failed:unclassified` (NF-2026-01621).
- A `Resolves: NF-...` line resolves its NeedFix from any commit paragraph, not only from git's final trailer block (NF-2026-01613).
- A detector-filed NeedFix resolves when its signal clears (an SDLC control band back at ok, a clean janitor step or worktree sweep) and the same row reopens with a new generation when the signal recurs, instead of being swallowed as a dedupe hit.
- The default worker cap is the observed core count minus two, clamped to 1..32, instead of a literal 4 (NF-2026-01080).
- Tool-policy tests skip sandbox-only failures only on measured capability (NF-2026-01627); the accepted-eval corpus tests seed and rebuild once per module, about 14 min to 77 s (NF-2026-01624).
- The validation failure receipt redacts only secret-shaped tokens (sk-, gh*_/github_pat_, xox*-, AKIA, JWT, Bearer/Basic, long hex and mixed-class base64), so reason codes, pytest node ids and paths in `diagnostic_tail` reach the reworking worker (NF-2026-01075).

## [0.12.61] - 2026-10-20

### Added

- A `Dockerfile` for the stdio MCP server, gated in CI by `scripts/mcp_stdio_smoke.py`.
- `server.json` for the MCP Registry; GitHub release notes are generated from this changelog, and the release build fails before publishing when that section is empty (NF-2026-01622).
- Every model the OpenCode CLI lists can hold the manager seat, including `xai/grok-4.7`.

### Fixed

- Storage GC sweeps aged worker scratch roots (about 27 GB on the measured store), and the dashboard flags a store over its size cap (NF-2026-01614).
- Storage GC keeps a live request's worker temp directory after an auth-retry relaunch (NF-2026-01619).
- A rework that reverts an inherited path to its canonical bytes no longer counts that path as candidate delta (NF-2026-01618).
- Repository-state containment checks map `subst` drive roots first (NF-2026-01594).
- The dashboard's cost ledger resolves the repository root once per build and reads routing facts and manager decisions without card or payload blobs: 5.7 s to 1.7 s on the measured queue (NF-2026-01615, NF-2026-01616).

### Changed

- The READMEs and landing page lead with the AI-manager story.

## [0.12.60] - 2026-10-20

### Fixed

- A writable worker attempt that changed nothing finalizes as `worker_failed` (`provider_no_effect`) instead of reaching review (NF-2026-01596).
- `reject_review` accepts an infrastructure `failure_category` for `to=pending`, and a zero-change infrastructure rejection reroutes the card in place with an audit receipt (NF-2026-01597, NF-2026-01600).
- The sparse validation checkout follows absolute imports into depth-1 repository directories, so `scripts/` siblings are present (NF-2026-01599).
- Native OpenCode providers such as xAI launch from the owner's credential store without a custom provider block; a sibling `opencode.jsonc` or `config.json` refuses that fallback, and the store opens through the shared read-only SQLite helper (NF-2026-01603).
- `opencode-go` runs one launch at a time (`AIWORKHUB_PROVIDER_LAUNCH_LIMITS` overrides it), and a refused VS Code LM readiness names the stale hosts it saw (NF-2026-01604).
- A VS Code LM quality reviewer gets one more read per distinct evidence-bearing read, up to seven, before submit is forced (NF-2026-01598).
- Cards whose `allowed_writes` name concrete dot-prefixed paths such as `.dockerignore` or `.github/workflows/ci.yml` launch again (NF-2026-01608).
- CI on `main` is green again: stale tests follow the current contracts, the finalizer tests are hermetic inside the AppContainer (NF-2026-01610), the duplicate-PID admission test no longer leaks its PID stubs into the launched worker (NF-2026-01611), and `process_launcher`/`worker_workspace` are back under the module-size ratchet.

### Changed

- The README front page is restructured for first-time readers, and a 1280x640 social preview card ships in `docs/assets/`.
- Each README keeps a single "What's new" section; `release_metadata.py check` fails CI when an older one is left behind, and the extension README drops 115 stale sections (64 KB to 13 KB).

## [0.12.59] - 2026-10-17

### Fixed

- A dead VS Code LM request whose bridge-cancel home is already gone is closed as a terminal `finalize_abandoned` instead of looping in `reconcile_pending` forever, `cancel()` reports that terminal state, and the finalize event normalizes the provider exit code (NF-2026-01574, NF-2026-01579).
- A process whose PID answers ACCESS_DENIED counts as alive only while `EnumProcesses` still lists it, so a recycled or vanished PID no longer pins a request as live (NF-2026-01584).
- Storage garbage collection removes a read-only hardlinked file inside an owned tree without touching the link outside it (NF-2026-01583), and removes AppContainer helper temp leaves through the owned rmtree while sweeping aged `awh-helper` leftovers (NF-2026-01576).

## [0.12.58] - 2026-10-17

### Fixed

- The dashboard opens fast after a reload: the Claude Code transcript usage cache persists across restarts and no longer thrashes its LRU past 512 files (NF-2026-01578), and the snapshot loads linked task cards in one query and reuses the storage readiness probe (NF-2026-01577).
- A rework whose predecessor changed nothing is credited for its hash-pinned inherited outputs under strict finalization, instead of failing as missing outputs (NF-2026-01553).
- Extension tests fall back to an owned OS-temp scratch root when the repository scratch base cannot be created, and a declared root equal to the repository is refused (NF-2026-01573).

## [0.12.57] - 2026-10-16

### Added

- The MCP runtime runs behind one stable launcher and is hot-swapped on install, so after this release a VSIX update no longer needs a VS Code window reload (NF-2026-01546).
- The manager console renders the chat transcript bounded, escaped and only when it changed.
- A manager can resolve one stale negative skill-evidence row by its source (NF-2026-01561).

### Fixed

- Directory-scoped skills match their cards, and NeedFix bug cards derive the bugfix family (NF-2026-01560).
- Source Graph `bodygrep` scores `token_and_file` lines by distinctive tokens instead of padding with common words (NF-2026-01563).
- `task_cost_ledger` folds summary route partitions and trims day rows; skill retirement anchors are summarized (NF-2026-01562).
- The task store proves committed drift before taking the write lease and retries the atomic JSON replace (NF-2026-01559, NF-2026-01557).
- Source Graph reports the writer's loop phase and hands a queued refresh to the next writer (NF-2026-01565).
- `accept_review` rebases a drift in an unrelated frozen input onto a revalidation on the current tree (NF-2026-01543).
- A refused `needfix_convert` names the transition that unblocks it; bug NeedFixes are stamped `bugfix` (NF-2026-01567).
- A finding disposition accepts a bare reviewer row id and stores it under the full name (NF-2026-01569).
- Routing opens a harness-behaviour circuit for `vscode_lm` and derives `opencode` for bare OmniRoute runners (NF-2026-01568, NF-2026-01554).
- The manager loop ends a stopped turn cleanly and gives pollers a resumable event page.
- A retired task keeps its outcome, so a purged finished task still counts as accepted on the roadmap (NF-2026-01564).
- A reviewer can finish after the orchestrator archives its own review card, and zero-change candidates skip the review chain (NF-2026-01544, NF-2026-01571).
- `manager_workforce_catalog` and `task_recover_blocked_rework` return compact default projections (NF-2026-01566).

## [0.12.56] - 2026-10-16

### Fixed

- `reject_review` pins the predecessor's `terminal_substatus`, so a relaunch after a `validation_failed` attempt is no longer refused as `rework_no_delta` (NF-2026-01556).
- `recover_blocked_rework` recovers a retained candidate across canonical drift that comes only from committed history descending from the attempt's base; uncommitted, assume-unchanged/skip-worktree and untracked re-creation drift still refuse (NF-2026-01558).
- A CLI worker result that reports an unreachable provider API is classified as a transient failure instead of a candidate failure (NF-2026-01470).
- Learning commits are accepted for archived cards that a manager accepted (NF-2026-01463).
- `claude_callback_wait` NeedFix closure recorded via a proper `Resolves:` trailer (NF-2026-01547, fixed in 0.12.54).

## [0.12.55] - 2026-10-16

### Fixed

- VS Code LM (GLM) routing reads the freshest host heartbeats first and prunes dead-window heartbeat files, so a live VS Code window is no longer rejected as `host_stale` (NF-2026-01550).
- OpenCode model discovery retries an `opencode models` probe that exits cleanly with no rows, the same as a timeout, before serving the last good list (NF-2026-01551).
- A rework whose sealed predecessor delta is rebased onto a newer canonical parent no longer fails `required_output_unchanged` on the untouched inherited output; the materializer records the digest of the bytes it wrote (NF-2026-01552).
- A rework that reproduces a predecessor rejected for an operational reason (validation environment, provider runtime, dependency or route, cancellation or timeout) is no longer refused as `rework_no_delta`; `candidate_code` and unknown categories still refuse (NF-2026-01555).

## [0.12.54] - 2026-10-15

### Added

- VS Code LM (GLM) workers carry semantic-edit anchors through the bridge and bind relocated ranges (NF-2026-01533, extension side).
- The manager edit CLI `scripts/manager_semantic_edit.py` takes `--expected-first-line`/`--expected-last-line` anchors and `--allow-escape-level-change`, and prints the refusal detail (NF-2026-01541).
- Every OpenCode Go model (`opencode-go/*`) is enabled by default; an exact `models.json` override still wins (NF-2026-01545).

### Fixed

- Source Graph `bodygrep` no longer stops after the first indexed files (NF-2026-01540).
- OpenCode model discovery retries a timed-out `opencode models` probe with a longer budget, keeps the last good list and names the failure in provider status (NF-2026-01545).
- An OmniRoute provider declared only in the OpenCode v2 `providers` block is projected into the worker (NF-2026-01511).
- VS Code LM workers never finalize while a shifted-coordinate edit recovery is outstanding (NF-2026-01539).
- `aiworkhub_claude_callback_ack` accepts the ids the callback wait hint tells the manager to pass (NF-2026-01547).
- A new manager session no longer receives wakes already delivered to an earlier session (NF-2026-01548).

## [0.12.53] - 2026-10-15

### Added

- Semantic edit binds a range by its expected first and last line: a prepare that names `expected_first_line`/`expected_last_line` relocates a unique same-span match within 16 lines, or refuses `semantic_edit_anchor_mismatch` with the real lines, a numbered context and the matching candidates (NF-2026-01533, Python side).
- Semantic edit reports trailing blank lines a range replacement drops and re-emitted lines that lost or gained a backslash level (NF-2026-01531, NF-2026-01532).
- A repository without its own executable registration falls back to the host-scope registration (NF-2026-01250).

### Fixed

- Semantic edit refuses a replacement that drops the first or last line of its range (`semantic_edit_range_edge_dropped`) or changes a backslash escape level (`semantic_edit_escape_level_changed`); `allow_escape_level_change` opts in to an intended escape change (NF-2026-01538).
- Model routes enabled in `.aiworkhub/config/models.json`, such as `vscode_lm` GLM 5.3 or an OmniRoute OpenCode route, are published as launch identities even without a workforce catalog row (NF-2026-01536).
- Dependency autolaunch no longer relaunches reviewer cards in a spin (NF-2026-01537).
- NeedFix card priority, risk and difficulty are validated against one vocabulary (NF-2026-01400).

## [0.12.52] - 2026-10-15

### Fixed

- Manager MCP: the initialize handshake has its own 120s cold-start budget, so the first start of a fresh runtime generation no longer fails with `mcp_initialize_failed:mcp_request_timeout`; the manifest reader no longer reports `manifest-unreadable` when the Windows sandbox denies the native realpath (NF-2026-01525, NF-2026-01528).
- OpenCode on Linux: OpenCode 2.x keeps provider credentials in the `credential` table of `opencode.db` instead of `auth.json`; the isolated worker HOME now projects them read-only from there, with `auth.json` as the fallback (NF-2026-01526).
- Semantic edit refuses a range replacement that turns a parseable Python/JS file into one that no longer parses (NF-2026-01527).
- A contained OpenCode worker whose loopback relay or bridge failed now reports that error in its status instead of a generic exit (NF-2026-01523).
- The manager-host validation-lane refusal is classified as `validation_lane_forbidden` instead of `auth_forbidden` (NF-2026-01529).
- Rework recovery keeps the authenticated sealed delta when the predecessor worktree is retained, so inherited required outputs are credited (NF-2026-01530).

## [0.12.51] - 2026-10-14

### Added

- OpenCode: an AppContainer worker reaches an owner-configured loopback provider such as OmniRoute on 127.0.0.1 through a port-scoped relay. The projected baseURL points at a per-worker port that the worker's pipe shim serves, and the host dials only the provider address from the owner's config. Only connections owned by a process in the worker's own job are carried, the container cannot add relay pipe instances, sources other than 127.0.0.1 are dropped, and a foreign listener on the relay port ends the worker; no LoopbackExempt and no new capability (NF-2026-01503).

## [0.12.50] - 2026-10-14

### Changed

- Claude: every Claude CLI seat now pins an explicit 5.5-family model (`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-fable-5-1`) instead of a bare alias that Claude Code resolved to older models; legacy claude_cli pins upgrade to their family's pinned id, vscode_lm routes keep their Copilot ids, and the workforce catalog attributes the 5.5 usage rows to its Claude CLI workers (NF-2026-01517, NF-2026-01522).

### Added

- OpenCode: a worker launched with an owner provider model such as `omniroute/<model>` receives exactly that provider block and model, with the apiKey from a literal, a host `{env:}` value or the owner's auth.json; an AppContainer worker still refuses a loopback baseURL until the port-scoped relay lands (NF-2026-01502).

### Fixed

- Storage: the janitor sweeps aged `.aiworkhub/temp` scratch and one-off runtime directories it never reached, skipping links, junction escapes and live owners (NF-2026-01449).
- Task lifecycle: a cancelled episode with no candidate keeps its sealed rework predecessor, and an emptied superseding worktree recovers from its sealed delta (NF-2026-01516, NF-2026-01519).
- Acceptance: the outcome receipt expects the bytes a three-way merge promoted instead of failing after canonical was written (NF-2026-01518).

## [0.12.49] - 2026-10-13

### Fixed

- OpenCode: a run that hit a provider error, recovered and finished its session is no longer failed because OpenCode exited 1 (NF-2026-01493).
- AppContainer: every Y:/Z: sandbox drive mapping is now removed with an exact pop, so the drive letters no longer pile up across worker runs (NF-2026-01498, NF-2026-01504).
- Task lifecycle: a card recovered from blocked no longer keeps a stale transient-retry schedule that relaunched it on its own, and the manager's recovery instruction now reaches the worker prompt (NF-2026-01512, NF-2026-01513).
- Task lifecycle: a reject that sends a card back to pending drops the earlier recovery instruction, so the relaunched worker sees only the new review feedback (NF-2026-01514).
- Acceptance: accepting a review with a manager correction now also holds the per-request lock, so retention GC can no longer quarantine the workspace while the correction is being revalidated (NF-2026-01515).
- Tests: the registry key-minting tests skip inside the AppContainer validation lane, where WRITE_DAC is refused (NF-2026-01496).

## [0.12.48] - 2026-10-13

### Fixed

- Launcher: `process_launcher.py` is back under the module-size ratchet; two helpers moved to `windows_appcontainer` and `vscode_lm_bridge` with no behaviour change (NF-2026-01492). This CI failure stopped 0.12.47 from publishing, so 0.12.48 is the first published build that carries every 0.12.47 change below.

## [0.12.47] - 2026-10-13

### Added

- Dashboard: a confirmed Restart button on pending, blocked and processing tasks. `aiworkhub_dashboard_task_restart` picks the canonical recovery path from the measured card state, settles a dead processing claim first and refuses a live one (NF-2026-01481, NF-2026-01483).
- Manager Chat: a Stop button and `aiworkhub_manager_loop_stop` end the running turn, record it as stopped by the owner, drop queued sends and park the wake, so the owner can switch model mid-run (NF-2026-01479).
- Manager Chat: a Copy button on every chat bubble and task block (NF-2026-01478).

### Changed

- Dashboard: the low-signal Coordinator routing / Known repos strip is gone; the snapshot fields stay.

### Fixed

- Manager Chat: reopening the panel no longer starts manager turns by itself; only an owner action arms the callback wake, and the model picker no longer defaults to the first model (NF-2026-01475).
- OpenCode: workers receive `OPENCODE_API_KEY` from the stored auth file (NF-2026-01474), and discovery lists only route-eligible models, not free-tier ones (NF-2026-01477).
- Reconciler: a transient-retry relaunch spawns a real worker instead of leaving a bare claim (NF-2026-01480).
- Launcher: launch-identity derivation skips a VS Code LM-family adapter whose bridge host is not launchable (NF-2026-01482).
- Launcher: the AppContainer Claude auth retry sees the real Roaming AppData, and the real Roaming folder stays protected (NF-2026-01484).
- Finalization: a host-lane retry of a `validation_failed` card reaches the task-store transition instead of being refused (NF-2026-01486).
- Accept: a failed accept restores the manager-corrected bytes it wrote (NF-2026-01469).
- Tests: Linux CI and the AppContainer validation lane are green again (NF-2026-01473, NF-2026-01489).

### Qualification

- Each change has regressions that fail before and pass after; the touched Python suites and the extension suite (`npm test`) pass. Installation and live replay are separate evidence.

## [0.12.46] - 2026-10-12

### Added

- OpenCode: OpenCode models join the workforce chain and the Manager Chat model picker, which now lists up to 256 OpenCode model rows (NF-2026-01454).
- Manager Chat: opening the panel restores the last session, Rotate starts a fresh one, a new Close button ends it, and each tool call shares one console row with its result.
- Session: a manager `session_write` can amend or redact one existing event.

### Changed

- Context: manager task and NeedFix tools return compact replies by default; the full card stays one `include_card` away (NF-2026-01447).
- Workers: Claude workers launch with Claude Code's own family aliases (`opus`, `sonnet`, `haiku`), so they follow the current Claude family (5.5 today) without a catalog change; the model picker shows each alias's resolved model id after its first run.
- Workforce: quality review is no longer routed to `deepseek_vscode_lm`.

### Fixed

- Extension: the MCP preflight trusts the server version from the `initialize` reply and skips the `dashboard_health` probe when it matches, so worker start no longer waits on a health call (NF-2026-01435).

### Qualification

- Each change has regressions that fail before and pass after; the touched Python suites and the extension suite (`npm test`) pass. Installation and live replay are separate evidence.

## [0.12.45] - 2026-10-11

### Fixed

- Workers: the NF-2026-01354 prompt-on-stdin guard now names every adapter whose plan carries the prompt on stdin. `grok_kilo_cli` and `opencode_cli` moved their prompt from argv to stdin in 0.12.34 (NF-2026-01417), but the guard set still named only claude/codex, so a launcher that lost a Kilo/OpenCode prompt would have spawned the CLI on an empty stdin instead of failing closed with `worker_prompt_not_delivered` (NF-2026-01423). Both copies (`runtime_adapters.PROMPT_ON_STDIN_ADAPTERS` and the standalone supervisor mirror) stay equal and are pinned by the existing drift test; the reviewer inline-packet set in `quality_review` follows the same four adapters.
- OpenCode auth: `opencode_go_api_key_env` reads the projected `auth.json` in an isolated worker HOME and returns the `opencode-go` API key as an `OPENCODE_API_KEY` env mapping, fail-closed (`{}`) for every other document shape (added with its regression tests; no caller yet).
- Worker supervisor: the `supervisor_error` salvage no longer re-raises a failing `child.poll()` (NF-2026-01456, measured on request 82cfa108be824721b03735d079a60b45: an AppContainer close-during-poll teardown error killed the supervisor with its persisted state still `running`, and the card landed `worker_failed:supervisor_incomplete`). The salvage read is guarded and the terminal record is always persisted; red/green regression included.

### Qualification

- Linux (WSL2 Ubuntu, kernel 6.18, real Landlock+seccomp): the 0.12.44 chmod no-op smoke test passes — chmod/fchmod return 0 without changing the mode, chown stays denied; `select_sandbox_backend` resolves `landlock`; the OpenCode landlock/bubblewrap launch-contract tests pass beside it.
- The `windows_appcontainer` parameter of the OpenCode launch-contract test now skips on non-Windows hosts symmetrically with the Linux-only parameters, so the suite is green on both OSes.

## [0.12.44] - 2026-10-11

### Fixed

- Linux worker sandbox: the 0.12.43 chmod no-op is limited to OpenCode workers (`opencode_cli`), the only CLI measured to need it. 0.12.43 applied it to every worker, and Kilo/Grok workers began aborting before doing any work (`MessageAbortedError: Aborted`, "Server did not acknowledge session completion"). All other workers get the 0.12.42 `EPERM` answer again (NF-2026-00153).

### Qualification

- Regressions pin the scope: `sandbox_argv` requests the no-op only for `opencode_cli` worker launches and never for validation, and `_landlock_exec` keeps `EPERM` without the flag. The Linux real-sandbox smoke test still needs a Linux run.

## [0.12.43] - 2026-10-11

### Fixed

- Linux worker sandbox: in worker mode (no validation exec scratch) the chmod family (`chmod`, `fchmod`, `fchmodat`, `fchmodat2`) reports success without changing any mode, instead of `EPERM`. OpenCode 2.x chmods its own database at startup and its standalone server died on `EPERM` ("Standalone server exited before reporting readiness") (NF-2026-00153). No metadata can change; ownership, xattr, timestamp and `ptrace` stay denied, and the validation lane keeps its broker and `EPERM` answers.

### Qualification

- Unit regressions cover the worker/validation split and the filter actions; a Linux-only real Landlock+seccomp smoke test checks that chmod returns 0, the mode is unchanged and `chown` is still denied. That smoke test is skipped on Windows and still needs a Linux run.

## [0.12.42] - 2026-10-11

### Fixed

- OpenCode workers on Windows: the compat CLI (winfix.5) no longer hangs inside the AppContainer when it stops an already-exited child, so the run reaches the model turn (NF-2026-01454).
- OpenCode workers on Windows: the worker MCP server runs on the host and the contained OpenCode CLI reaches it through the pipe shim, as Claude workers do. Before this, the `awh` server closed because the sandbox cannot run the venv Python (NF-2026-01454).
- Live output: worker JSONL redaction leaves JSON escape sequences (`\uXXXX`) intact, so long non-ASCII provider lines stay parseable instead of showing as unparsed lines.
- Extension: activation sets a short dual-stack connect fallback at runtime, because VS Code drops `NODE_OPTIONS` for the shared extension host (NF-154).

### Added

- Live output: OpenCode/Kilo JSONL parts (reasoning, assistant text, tools, step metrics) and DeepSeek/GLM VS Code LM events (tool requests, tool turns, request progress) render as readable timeline rows; reasoning chunks and provider heartbeats are coalesced.

### Known limitations

- Kilo (`grok_kilo_cli`) cannot start inside the Windows AppContainer: its embedded Bun `fs.promises.realpath` fails with `EPERM` on every path. Use Grok through OpenCode.

### Qualification

- Each change has regressions that fail before and pass after; the touched suites and the extension tests pass. Installation and a live OpenCode replay are separate evidence.

## [0.12.41] - 2026-10-09

### Fixed

- Workforce: `workforce_rank` and `environment_preflight` decide route-contract tool capabilities from one vocabulary, so a catalog spelling can no longer make rank and preflight disagree (NF-2026-00731).
- Finalization: `retry_finalization` re-measures a candidate in the host lane when its validations fail only because the AppContainer lane cannot execute them, instead of stranding a correct candidate (NF-2026-01030).
- Source Graph: file enumeration honours `.gitignore`; ignored paths are excluded and dropped on refresh, while force-added tracked files stay indexed (NF-2026-01393).
- Rework: a rework that reproduces a `validation_failed` predecessor byte for byte with passing validation is accepted as the recovery instead of being refused as `rework_no_delta` (NF-2026-01405).
- Validation: a ctest row that found no tests is a failure, never a pass (NF-2026-01338).
- Skills: mined procedure steps are cut to the registry's byte bound instead of the whole proposal being refused for one long step (NF-2026-01432).
- Task creation: a `template_unclassified` refusal names the closest template, the differing field and the audited escape (NF-2026-01441).
- Quality review: deleted lines no canonical symbol owns are reviewed under the module target in indexed files instead of raising a permanent `deleted-symbols-unresolved` unknown (NF-2026-01437).
- Terminal classification: a Claude per-response output-token cap is a transient provider failure that retries instead of blocking the card (NF-2026-01439).
- Reconciler: a card held for a transient retry is relaunched exactly once after its `retry_not_before`, instead of waiting for a manual retry (NF-2026-01438).

### Qualification

- Each change has regressions that fail before and pass after; the touched suites pass. Installation and live replay are separate evidence.

## [0.12.40] - 2026-10-09

### Fixed

- Rework: the base-drift rebase uses the predecessor's recorded launch-time canonical blob as its three-way ancestor, so a predecessor provisioned over promoted-but-uncommitted canonical bytes no longer fails its relaunch with a false `rework_base_drift`; an unrecorded or digest-mismatched blob keeps the `base_oid` ancestor, and a predecessor deletion over an unchanged ancestor propagates (NF-2026-01431).

### Qualification

- Each change has regressions that fail before and pass after; the touched suites pass. Installation and live replay are separate evidence.

## [0.12.39] - 2026-10-09

### Added

- Dashboard: the Tool Recipes window lists each recipe with its origin (canonical, conditional, mined), family, version, run counts, exit distribution and last use, and opens a per-recipe detail view instead of one aggregate line (NF-2026-01424).
- Tool recipes: every accepted learning commit mines the recurring validation commands of accepted cards into proposed tool recipes on its own, the same way skills are mined (NF-2026-01425).

### Qualification

- Each change has regressions that fail before and pass after; the touched suites pass. Installation and live replay are separate evidence.

## [0.12.38] - 2026-10-08

### Added

- Skills: an accepted learning commit mines recurring lessons and proposes complete skill drafts on its own; a draft the registry already holds is reported as already proposed, never as a refusal (NF-2026-01412).
- Skills: a proposed skill activates on its own once two independent accepted actors back it and no unresolved negative evidence argues against it; `aiworkhub_manager_skill_evidence_sweep` backfills evidence from past learning commits and reports skips by reason (NF-2026-01411).
- Dashboard: the Skills window lists each skill with its lifecycle, owner, stages, usage counts and last use instead of one aggregate line (NF-2026-01399).

### Fixed

- Skills: learning-commit evidence reaches every stage a card traversed (first launch stage and rework), and a rejected review no longer stamps negative evidence on a skill (NF-2026-01411).
- Skills: one over-cap skill no longer aborts the whole skills packet; it is excluded with a per-record reason, the rest are injected, and propose() refuses a record the packet could never emit (NF-2026-01416).
- Grok (Kilo) and OpenCode workers receive the prompt on stdin instead of as one argv element, so a normal-size card no longer fails at spawn on Windows with `command_line_too_long` (NF-2026-01417).

### Qualification

- Each fix has a regression that fails before and passes after; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.37] - 2026-10-08

### Added

- vscode_lm: the task live output previews the worker's text and reasoning while it runs (NF-2026-01380).
- OpenCode: the manager seat declares and runs a readable-reasoning model variant, so its thinking streams into Manager Chat (NF-2026-01384).
- Promotion three-way merges a candidate whose canonical parent changed since launch instead of refusing it (NF-2026-01381 part A).

### Fixed

- Manager Chat: the model picked in Manager Chat becomes the manager seat identity, and accept records that seat first (NF-2026-01383).
- Task plan: a launched card no longer reserves its write scope; only an in-place canonical writer blocks an overlapping launch (NF-2026-01381 part B).
- vscode_lm worker bridge: a forced review offers only submit, and staged ranges after the first refund a free-phase turn (NF-2026-01388, NF-2026-01385).
- vscode_lm worker bridge: a bottom-up range ending above the first line-count change keeps its coordinates; finalize never drops a stage rejected for fresh-pair recovery, and an outstanding recovery counts toward the bounded finalize escape (NF-2026-01404).
- Skills: an ordinary card derives its skill selection context, so skills are selected and earn usage evidence (NF-2026-01397).
- Task FSM: a declared but unrun validation is never a measured pass (NF-2026-01392).
- Worker workspace: a validator's `__pycache__/*.pyc` is shell residue, never a scope violation (NF-2026-01390); an untracked nested repository or worktree is never canonical delta (NF-2026-01391).
- Promotion merge: `git merge-file` runs outside the caller repository, and a git die exit is never a conflict count (NF-2026-01401).
- `retry_finalization` records the verified calling manager, never Codex (NF-2026-01394).
- Context-ack evidence reports the coordinator-bound acknowledgement only for an absent receipt; a found but unverifiable receipt keeps its specific reason (NF-2026-01395).
- A launch that names runner, topic and adapter but no model pins the runner's canonical model, so a `claude_cli` worker no longer runs on the CLI account default (NF-2026-01407).

### Qualification

- Each fix has a regression that fails before and passes after; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.36] - 2026-10-06

### Fixed

- vscode_lm worker bridge: one staged edit per required output is readiness, not completion. The bridge no longer finalizes offline the moment every required output has a staged edit; it finalizes on the worker's own `aiworkhub_manager_semantic_edit_finalize`, under forced staging, or after a turn with no Source Graph/stage progress, so a worker can land a second edit in an already-staged output. A Source Graph no-progress stop with every required output staged now finalizes that work instead of failing the run (NF-2026-01378).
- Manager Chat: a Claude turn whose CLI rejects `--thinking-display` retries once without the flag and remembers the rejection for the process, instead of failing the turn with `unknown option` (NF-2026-01353).
- OpenCode: a statusless `provider.no-route` error is sealed as a typed route failure instead of an unclassified terminal (NF-2026-01374).

### Qualification

- Each fix has a regression that fails before and passes after; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.35] - 2026-10-06

### Fixed

- vscode_lm worker bridge: a `aiworkhub_worker_semantic_edit_apply` call that omits `idempotency_key` gets one derived from the exact (`target_id`, `new`) pair, so the fresh prepare/apply pair that follows a coordinate-shifting stage no longer fails `semantic_edit_apply_input_invalid` for every emulated-transport model; a model-supplied key is unchanged and the native MCP contract stays strict (NF-2026-01373).
- .NET worker seed: with `CentralPackageTransitivePinningEnabled=true`, the synthetic restore also seeds the `Directory.Packages.props` `PackageVersion` rows that pin transitive packages, through the same identity/version allowlist gates, when no direct or global reference already declares the identity (NF-2026-01366).

### Qualification

- Each fix has a regression that fails before and passes after; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.34] - 2026-10-06

### Fixed

- Manager Chat seat: the owner's explicit pick (continue, restore, a picked model, binding a route for a turn) stamps `ManagerSession.updated_at` and renews the manager seat lease, so a conversation idle past `MANAGER_CHAT_SEAT_LEASE` becomes the manager again; opening the panel never does. `aiworkhub_manager_loop_continue` accepts `backend_id`/`model`, authorized like a send's route and pinned without starting the backend, and the webview sends the picked model with it. The dashboard target and the repository/coordinator lines show `manager_chat <backend>/<model>` instead of the window route (NF-2026-01376).
- OpenCode workers: the generated config uses the native `mcp.servers.awh` shape with `codemode: false`, so OpenCode 2.0.16 no longer migrates it into Code Mode and hides the direct `awh_*` tools; workers launch `opencode run --standalone` instead of sharing the managed-service port 55552.
- A refused `aiworkhub_worker_semantic_edit_apply` names each invalid field (`invalid_fields`) and the exact `next_call` shape instead of one undifferentiated `semantic_edit_apply_input_invalid` (NF-2026-01373).
- vscode_lm bridge: the create obligation follows the published `required_create_paths` (create paths ∩ required outputs); a chosen optional create stays fidelity-checked, and absent metadata keeps every authorized create mandatory (NF-2026-01330).

### Qualification

- Each fix has regressions for its new contract; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.33] - 2026-10-06

### Fixed

- Worker Source Graph rework overlay: an inherited path whose extraction status is `unsupported_fail_closed` (for example `CMakeLists.txt`) is digest-bound `file_evidence_only` evidence instead of failing every worker Source Graph call; an unknown status still fails closed (NF-2026-01369).
- A provider-relaunched rework whose changed paths and sha256 equal the predecessor's sealed `changed_path_hashes` terminates `worker_failed` with `rework_no_delta`, classified as candidate code, instead of reaching `review_ready`; `validation_only_replay` is unaffected. Supervisor-injected orientation no longer satisfies the worker Source Graph gate when every live Source Graph call the worker made failed (`source_graph_live_calls_all_failed`); a malformed or non-dict failure record fails closed (NF-2026-01370).
- The Release workflow's exact-commit CI provenance check waits for the push CI run at the release SHA (rescans every 30 s, up to 3000 s) instead of checking once; main and the tag are pushed together, so the single check always ran while CI was still in progress and rejected every release. A completed non-success run fails at once, and the deadline fails closed (NF-2026-01372).

### Qualification

- Each fix has regressions for its new contract; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.32] - 2026-10-05

### Fixed

- AppContainer .NET prerestore: `.slnx` and `.slnf` targets, the canonical solution selected over a sibling, and projects added by the card restored through a literal-XML synthetic seed (`AIWorkHubRestoreSeed.csproj`); a supplementary seed behind a canonical restore never blocks on a deleted or unsupported candidate project, while a strict seed still names a project its solution lists but lacks (NF-2026-01366).
- `ProcessManager._build_adapter` selects the repo-owned executable registration from the canonical repository for every launch path; the isolated launch had passed its worktree, so the registry was never read and the registered OpenCode compat binary was ignored. A malformed or SHA-mismatched registration still fails the launch closed (NF-2026-01250).

### Qualification

- Each fix has a regression that fails before and passes after; the touched suites and the full suite pass. Native OpenCode/Muse provider and MCP qualification inside the AppContainer is separate live evidence.

## [0.12.31] - 2026-10-05

### Fixed

- New `windows_build_env`: the derived MSVC/Windows Kit build environment (vswhere, or a probe of the Program Files install tree where vswhere answers nothing inside an AppContainer), registry `PATH` appended behind the caller's own, `CMAKE_GENERATOR=NMake Makefiles` and `_CL_=/Z7` defaults in an AppContainer, each only where the caller declared none. It is applied to `worker_launch_env` for the `windows_appcontainer` backend and to every AppContainer validation command; `ninja: fatal: CreateNamedPipe: Access is denied` terminates as `validation_unsupported_in_sandbox` (NF-2026-01337).
- AppContainer validation adapts `dotnet build/test/restore/publish` (derived Program Files, per-request NuGet and artifacts paths, a host-cache restore source) (NF-2026-01366).
- `aiworkhub/__init__.py` makes the MSVC CRT default file mode binary through capability detection on `os.O_BINARY`; it covers the audited bare `os.open` sites without per-call edits (NF-2026-01365).
- `validation_route_backend_mismatch` is a control-plane terminal cause (NF-2026-01346).
- The host-git spec tests skip inside an AppContainer lane, whose own temp is container-writable by design.
- The NF-2026-01113 rework rebase reads EOL attributes from the successor base (`--attr-source`) for both its clean and smudge filters: a sparse worktree holds no `.gitattributes`, and git 2.47 then converted nothing, so an `eol=crlf` repository received LF merged bytes.
- `output_spill_store.retrieve_text` treats `NotADirectoryError` like a missing file, so a repository spill root occupied by a file falls through to the worker-writable root on POSIX (NF-2026-01162).
- `windows_appcontainer.is_python_executable` parses its argument as a Windows path on every host.
- Linux/macOS CI: fake CLIs and owner-only token/status files get their mode at `os.open` creation, Windows-only AppContainer tests skip elsewhere, the live probe imports `msvcrt` only on Windows, the NF-2026-01107 listing test allows the signal-0 liveness probe, and the dashboard snapshot test no longer reads the host checkout's context graph.

### Qualification

- Each fix has regressions that fail before and pass after; the touched suites and the full suite pass, and the live clang-cl and CMake/NMake/ctest builds pass inside the AppContainer validation lane. Installation and live replay are separate evidence.

## [0.12.30] - 2026-10-05

### Fixed

- `platform_io.durable_atomic_replace` opens the Windows fsync descriptor with `O_BINARY`; the CRT text-mode `O_RDWR` open stripped a trailing Ctrl-Z (0x1A), truncating a published SQLite partition by one byte and failing Source Graph prewarm for quality reviewers (NF-2026-01365).
- `bodygrep` scans first-party files before vendored directories (`third_party`, `third-party`, `thirdparty`, `3rdparty`, `vendor`, `vendored`) with deterministic resume, so vendored literal matches cannot starve first-party hits (NF-2026-01363).
- `supervisor_spawn_failure_cause` accepts the launcher-minted `worker_prompt_not_delivered:<detail>` shape; terminal log retention owns `<rid>.prompt`, `<rid>.relaunch-spec.json` and `<rid>.attempt1.*`; its enforcement lock is per repository (NF-2026-01360, NF-2026-01362).
- The `list_processes` summary view includes `concurrency_limit` and `workforce_cap` (NF-2026-01359).
- The AppContainer `sitecustomize` docstring no longer prints a `SyntaxWarning` in every validation run.

### Qualification

- Each fix has regressions that fail before and pass after; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.29] - 2026-10-05

### Fixed

- Reviewer and combined-validation workspaces skip live `.aiworkhub` runtime files (`*.sqlite-wal`/`-shm`, `*.db-wal`/`-shm`, `*.lock`, `*.sock`, `credentials/`, `worktrees/`, `backups/`) so a byte-range-locked file no longer fails a concurrent reviewer launch with a bare `[Errno 13]`; a filename-less launch `OSError` now records its `launch_phase` and aiworkhub raising frame (NF-2026-01358).
- The Claude auth-retry relaunch replays the persisted prompt and launch spec after verifying the prompt SHA-256, the declared stdin byte count and argv; otherwise it fails closed as `spawn_failed`/126 with `worker_prompt_not_delivered`. The first attempt's logs are kept as `<rid>.attempt1.*` (NF-2026-01354).
- `process_launcher` admits launches through `repo_policy.resolve_workforce_cap` (ceiling 32), and `manager_bootstrap` and `list_processes` report `workforce_cap` (NF-2026-01359).
- Enabling a model in Settings lifts its own disabled adapter gate and pins that adapter's other models off (NF-2026-01355); a legacy AITools `entries_fts` is rebuilt to the canonical index so manager KB upsert stops failing (NF-2026-01356).
- `manager_bootstrap` and `repo_current` report `runtime_generation` with a warning when the serving generation is stale, and the extension points the Claude Code `.mcp.json` at the stable `aiworkhub-mcp-server.py` launcher, keeping other env such as `AIWORKHUB_MAX_PROCESSES` (NF-2026-01357).

### Qualification

- Each fix has regressions that fail before and pass after; the touched suites and the full suite pass. Installation and live replay are separate evidence.

## [0.12.28] - 2026-10-05

### Fixed

- Manager Chat event log is bounded by bytes and polls read only its tail (NF-2026-01233, NF-2026-01244); a failed CLI turn is one error with the provider's own text (NF-2026-01232); a first Send binds the persisted conversation (NF-2026-00989); rotation uses the provider's measured context fill (NF-2026-01238); a streamed partial survives a mid-turn assistant message (NF-2026-01230).
- Manager Chat panel: Enter sends, Shift+Enter keeps a newline; a server-side rotation is followed (a `session_close` and a periodic poll pull status); the Thinking timer belongs to one session and turn; a refused send reverts Running and restores the text.
- `aiworkhub_manager_loop_send` queues an owner message behind a running turn (bounded, in memory, ahead of the next callback wake) and `aiworkhub_manager_loop_status` returns `send_queue`.
- Claude manager turns request summarized thinking, so reasoning reaches the panel.
- `_claude_windows_manager_identity` counts `py.exe`/`pyw.exe` as a re-exec hop (same-user SID per hop, hop limit unchanged) (NF-2026-01005); a system quality reviewer inherits its target's callback route and a reviewer-create failure releases the deferred review wake (NF-2026-01095).
- Callback outbox: seeding looks up the provider a row is stored under, a rebind supersedes duplicate wakes on one route, a verified manager bootstrap adopts other providers' pending wakes, the Claude lane refusal names the owning route, and `callback_outbox_stats` reports `pending_by_provider` (NF-2026-00843, NF-2026-00972).

### Added

- Manager Chat image attachments: up to 4 PNG/JPEG/GIF/WebP images of at most 5 MiB per message, checked by magic bytes and stored once by content hash under the session store; only paths reach the backend and the log records only the count.

### Qualification

- Each fix has regressions that fail before and pass after; the touched suites pass. Installation and live manager replay are separate checks.

## [0.12.27] - 2026-10-05

### Fixed

- `agent_retry_finalization` re-mints a toolchain authority receipt that fails only with a drift code (card/cache identity, PATH, registry, repository fingerprint, executable identity); tamper failures stay fail-closed before any transition (NF-2026-01349).
- `recover_blocked_rework(scope_rejection_resolved=true)` admits a scope-rejected card that retention blocked as `finalize_failed` for the same launch request, so the two recovery gates no longer contradict each other (NF-2026-01350).
- Attempt-artifact re-reads ride out transient Windows read denials, and a filename-less `[Errno 13]` in finalization names its raising frame (NF-2026-01351).
- Rework feedback has one 8000-byte cap: `reject_review` and `recover_blocked_rework` store text within it whole and refuse longer text (`reject_reason_too_large` / `feedback_reason_too_large`) instead of truncating it (NF-2026-01352).

### Qualification

- Each fix has regressions that fail before and pass after; the touched suites pass. Installation and live worker replay are separate checks.

## [0.12.26] - 2026-10-04

### Fixed

- A manager-recovered blocked card is no longer rerouted as a review rejection because an earlier rejection's feedback outlived it (NF-2026-01344).
- Shell residue (an empty `$null`/`nul` file, any `*.stackdump`) is neither scope-checked nor promoted, and `agent_retry_finalization` accepts `scope_rejected` without relaunching the provider (NF-2026-01345).
- A validation-only replay of a card with dependencies carries a toolchain receipt bound to the identity the finalizer checks; receipt refusals are typed diagnostics instead of `unclassified` (NF-2026-01346).
- The crash-retry packet stays within its cap: an oversized inherited path list becomes a count, digest and rework-overlay pointer, and a refusal names the measured size (NF-2026-01347).
- Runtime JSON writes ride out transient Windows sharing denials with a bounded retry; exhaustion names the operation and path (NF-2026-01348).

### Qualification

- Each fix has regressions that fail before and pass after; the touched suites pass. Installation and live worker replay are separate checks.

## [0.12.25] - 2026-10-04

### Fixed

- Windows AppContainer validation runs every command with the request's own temp directory. CreateProcess into the container replaced TEMP/TMP with the adapter-shared `...\AC\Temp` (stale build caches, failing `git init`); the exec scratch now lives under the request home, and a non-Python command starts under a Python trampoline whose site shim puts TEMP/TMP back on the request scratch (NF-2026-01341).
- The recorded validation command stays the declared argv; exit codes, including unsigned Windows NTSTATUS values, are preserved.
- Includes 0.12.24: authenticated same-range editor corrections are recovered (NF-2026-01322).

### Qualification

- AppContainer launcher, exec-scratch, interpreter-parity and worker-workspace regressions pass; an opt-in live AppContainer probe shows a nested child sees the request scratch instead of `AC\Temp`. Installation and live worker replay are separate checks.

## [0.12.23] - 2026-10-03

### Fixed

- Windows Source Graph writer contention uses a verified process-creation identity through the platform interface; PID-only or unknown identity stays fenced.
- Foreign-process signalling, private ownership, atomic publication and existing safety gates are unchanged.
- Canonical OpenCode executable binding and AST closure caching are included. Full sandboxed Muse/MCP startup and Manager Chat end-to-end qualification remain unclaimed.

### Qualification

- Independent Windows creation-identity, daemon, platform and invariant regressions pass. Installation, activation and live worker replay are separate checks.

## [0.12.22] - 2026-10-03

### Fixed

- Editor workers may stage an explicitly allowed output outside the mandatory-output set. Mandatory completion is not a second filesystem authorization scope.
- Exact allowed-write/action contracts, semantic hashes and ranges, substantive-content checks and required-output completion remain enforced.

### Qualification

- An old-source red regression and repaired production collector/text transport pass; independent bridge, console and Python checks pass.
- This is a Task MCP restoration, not completed Manager Chat, sandboxed OpenCode/Muse, context-policy or Skills integration. Installation and live worker replay require separate evidence.

## [0.12.21] - 2026-10-03

### Fixed

- Authorized complete-create editor-worker payloads use an independent 255 KiB bound, restoring measured 16,988- and 19,503-byte stages rejected by the general 16 KiB guard.
- Reads, range edits, malformed operations and requests outside the card scope retain 16 KiB. Payload fidelity, semantic authorization and mandatory-output gates are unchanged.
- Oversize results and traces report the actual selected bound.

### Qualification

- Discriminating old-source regressions, the full Node bridge suite and 100 Python bridge tests passed independently. Packaging, installation and live activation are separate checks.
- Full Manager Chat, shared all-seat context policy, sandboxed OpenCode/Muse and Skills completion are not claimed.

## [0.12.20] - 2026-10-03

### Fixed

- Editor language-model workers use a dedicated, explicitly write-gated MCP connection instead of the read-only dashboard connection. Source Graph, semantic prepare and apply share one authenticated worker session.
- The worker connection cannot launch processes; dashboard gates remain closed and server task/claim/scope/HMAC checks remain authoritative.
- Closing Manager Chat or the dashboard preserves worker edit targets; repository changes and extension deactivation dispose the worker connection.

### Qualification

- Independent full extension qualification passed across 64 test files; 16 Python worker authorization regressions passed. The Python runtime is unchanged from the separately qualified 0.12.19 source apart from the release version literal.
- Packaging, installation and the genuine live existing-file edit canary remain to be verified. Manager Chat completion, sandboxed OpenCode/Muse startup and Skills invocation coverage are not claimed.

## [0.12.19] - 2026-10-03

### Fixed

- Windows worker validation prefers repository-local temporary storage over inherited host temporary paths.
- VS Code language-model workers continue on verified Source Graph progress while retaining duplicate and no-progress safeguards.
- Zero-diff disposition fixtures enable Git long paths and use owned cleanup for read-only Git objects.

### Qualification

- Restoration candidate only: focused independent checks passed; full final Python qualification is pending after a previous run reported 35 failures. Installation and live activation are not yet verified.
- This release does not establish completion of Manager Chat, sandboxed OpenCode/Muse startup or Skills invocation coverage.

## [0.12.18] - 2026-10-03

### Added

- Manager Chat renders glyph blocks, merged command output, expandable diffs, task links, a measured usage footer and context hairline.
- Safe DOM Markdown, transient live partial text, frame-coalesced rendering, 400-block pagination, scroll control and final-only screen-reader announcements are wired through the actual chat panel.
- Both dashboards display main and subagent Claude transcript usage separately as unpriced repository history, without adding it to canonical task costs.

### Fixed

- Empty-output workers await explicit completion instead of being finalized after their first test-only stage.
- Source Graph progress is recognized from returned source evidence and verified chained pages; duplicate and no-progress protection remain enabled.
- Pristine pending cards can be explicitly rerouted to an eligible implementation worker with audited provenance and atomic concurrent-claim protection.
- Skills adoption totals use the measured registry rather than eight rendered rows; accepted learning decisions now feed the existing bootstrap evidence path with exact native acceptance and actor binding.
- Declared worker contexts include digest-bound, task-scoped Development Rules with deduplicated path applicability; cards without that context contract retain their existing behavior.
- Cost headers distinguish unavailable cost from observed zero and label partially priced totals with measured coverage.
- Extension tests isolate child homes, configuration and temporary files inside the repository, protecting live manager routes.
- Windows callback registry snapshots use shared, no-follow reads and pinned-parent publication so atomic updates do not transiently hide a live instance; default platform rename behavior is unchanged.

### Qualification

- Full canonical Python qualification passed (15,614 tests, 444 skips, two warnings and three subtests); all 64 extension test files passed. Live activation remains pending; sandboxed OpenCode/Muse startup is not claimed fixed.

## [0.12.17] - 2026-10-03

### Added

- A developer tool, `scripts/capture_manager_stream.py`, records one real manager turn as a redacted provider-stream fixture: repository, working-directory and home paths in every spelling (including nested JSON and Claude's project-slug form), the user name, e-mail addresses, UUIDs and OpenCode session ids become fixed placeholders, also when a value is split across Claude deltas. Recorded Claude, Codex and OpenCode manager streams are committed as test fixtures (NF-2026-01235, NF-2026-01237).

### Fixed

- Transient Source Graph recovery contention is retried on a short bounded backoff with a per-job budget instead of failing the refresh job, `refresh_now()` passes the recovery gate, and a stale retryable recovery error is cleared (NF-2026-01218).
- A deferred review wake is no longer pre-empted by the seeded `review_ready` row, and the manager-ready wake is always announced by re-arming an already delivered row of the same episode (NF-2026-01220).
- Semantic-edit coverage excludes inherited-unchanged rework paths, derives new files from the empty placeholder baseline and labels no-change runs `no_changed_paths`, so a rework attempt is no longer reported as raw edits it never made (NF-2026-01222).
- A Manager Chat model switch or backend re-bind restores the session's own conversation in the new backend's brief (NF-2026-01225).
- A Claude failure result carries its own text as the Manager Chat provider error instead of the subtype `success` (NF-2026-01226).
- A Manager Chat wake callback is acknowledged only after its turn finished and was delivered; a failed turn keeps it and is retried on a backoff (NF-2026-01227).
- The Manager Chat event log appends one line per event and bounds payload fields on their own, so a long reply keeps its text (NF-2026-01228).
- The Manager Chat seat check reads a 512 KiB tail of the event log, so a session whose newest event is a long reply still counts as active (NF-2026-01244).
- A manager seat child's `PWD` names the directory it was started in, so an OpenCode seat works in the manager repository (NF-2026-01236).

## [0.12.16] - 2026-10-02

### Fixed

- Source Graph recovery rolls a hot journal back on a private staged copy and publishes it through the staged-generation path instead of opening the canonical index writable. A reader holding the index no longer turns recovery into a 33 s raw `database is locked` under the writer lease: contention is a typed, retryable standby (`publish:sqlite_busy`, or `connect:snapshot_changed` when another opener rolled the index back between the two copies) reported in about a second (NF-2026-01186).
- A failed `vscode_lm` tool turn reports its real reason instead of `mcp_unavailable`, and the sanitized message still never carries raw child output, environment values or filesystem paths (NF-2026-01201).
- Only consecutive malformed `vscode_lm` replies exhaust the invalid-JSON budget: the counter resets after every parsed envelope (NF-2026-01200).

## [0.12.15] - 2026-10-02

### Added

- PlatformIO owns a repo-local worker sandbox plan and a CPU-derived slot lease: worker HOME, TEMP, cache, state, config, workspace and log storage is planned under `<repo>/.aiworkhub/runtime/sandboxes/slots/<slot-id>`, with no admin, no drive letter and no path derived from the user profile or the system temp directory. Nothing calls it yet; the launcher wiring is a later change (01173 part A).
- A Windows restricted-token launch primitive starts a child under a restricted primary token at Low integrity inside a kill-on-close Job and writes one DACL on the slot root, refusing a UNC, device, reparse-point or out-of-sandbox root before any descriptor write. It needs no elevation, touches no ancestor ACL and is not yet wired into the worker launch path (01173 part D).

### Fixed

- A launch that fails before a worker runs leaves the card recoverable on the same task ID: the exact claim persists the request linkage before the fallible preflight, the failure records its request id on the blocker, and terminal retry and dead-processing reconciliation accept an unattached card while still refusing a contradicting request id. A legacy blocked card without linkage is recovered through its task-event trail as `legacy_unlinked` (NF-2026-01192, NF-2026-01202).
- An advisory runtime notice no longer masks a worker's lifecycle state and liveness: process readers take the last lifecycle row, and `status()` returns the latest advisory separately as `runtime_notice` (NF-2026-01194).
- A validation-only replay that fails before any declared command runs terminalises `finalize_failed`, not `validation_failed`; a replay whose declared command ran and failed keeps `validation_failed` with its receipt (NF-2026-01195).
- A blocked-rework recovery that keeps the rejected candidate seals a rebind the reroute can authenticate, so the sequence no longer fails with `reroute_manager_rejection_identity_mismatch` (NF-2026-01196).
- A rejected learning commit requires a manager rejection that actually landed for that exact request (NF-2026-01197).
- A failed promotion write reports `promotion_write_failed:<relative>:<op>:errno=<n>:winerror=<n|none>` instead of a bare errno, and a transient sharing violation on replace or unlink is retried with a bounded backoff (NF-2026-01198).
- A retained rework predecessor's path hashes and sealed delta come from one capture, so a write between two reads can no longer publish a pair that fails authentication (NF-2026-01199).
- A worker prompt lost before the supervisor reads it rejects the launch instead of starting the worker on empty stdin (NF-2026-01159).
- Tests take the toolchain-authority test key from one conftest fixture, so a contained validation lane never needs the on-disk key (NF-2026-01204, NF-2026-01213), and three timing-dependent tests wait on the observed state instead of a fixed budget (NF-2026-01191).

## [0.12.14] - 2026-10-01

### Added

- Validation evidence and the review packet carry pytest outcome counts and the first failure block for each pytest validation row, and the packet reports `validation_skipped_total`, so a reviewer sees what a command measured instead of only its exit code (NF-2026-01155).

### Fixed

- A rework launch whose predecessor paths were cleanly rebased onto a drifted main no longer fails with `rework_overlay_hash_mismatch`: the overlay seals the rebased bytes when they match the post-seed workspace baseline, and foreign bytes are still refused (NF-2026-01187).
- Windows child termination is a bounded ladder that ends in the kill-on-close Job and never reports a live child as stopped (NF-2026-01166).
- The VSIX packaging test fixture builds into the validation scratch root and leaves the release `dist` untouched (NF-2026-01183).
- A Codex manager that switched to another repository can switch back: the shared-route identity takes the owner window from a coherent ownership-ledger projection, so the reverse transfer no longer fails with `route_ownership_epoch_conflict` (NF-2026-01188).

## [0.12.13] - 2026-10-01

### Added

- A verified manager can record an audited disposition of one non-blocking reviewer finding: `aiworkhub_manager_review_finding_dispose` stores an append-only receipt bound to the candidate digest and the verified reviewer receipt; a dismissed LOW/MEDIUM finding with counter-evidence lifts only its own refinement blocker, and a high/critical finding cannot be disposed (NF-2026-01170).
- The task store can resolve a `scope_rejected` card on the same task ID: `recover_blocked_rework(scope_rejection_resolved=True)` is always clean-root, requires feedback, verifies the rejected request identity and replays idempotently (NF-2026-01169).

### Fixed

- `review_finding_disposition_candidate_unavailable` carries a `detail` object naming the unresolved identity fields, the task status and the request ids, and terminal evidence that belongs to another request is never bound (NF-2026-01180).
- `retained_terminal_candidate_identity_invalid` names the first failing check as a `:<check>` suffix from a closed vocabulary; `:no_candidate` is the case that needs `clean_root_if_predecessor_missing` (NF-2026-01181).
- A role-bearing pytest validation that passed zero tests is unmeasured, not passed: the behavioral gate fails with `behavioral_evidence_unmeasured:<roles>` when such a row exits 0 with only skips (NF-2026-01165).
- A malformed FTS5 index met at savepoint release or at commit is repaired or reported as a corrupt-index error instead of failing every Source Graph build (NF-2026-01172).
- A lost Windows identity-slot race no longer overwrites a real Source Graph build error; daemon health keeps the earlier `last_error` and records the race in `last_slot_contention_at` (NF-2026-01175).
- Git pipes in the worker workspace are decoded as UTF-8 with replacement instead of the locale codec, so one unmapped byte on a cp1251 host no longer returns an empty stream with rc=0 (NF-2026-01178).
- A freshly provisioned worktree no longer shows seeded files as modified (NF-2026-01168).
- A causeless workspace-GC row no longer overwrites the recorded terminal reason, and a typed credential category classifies as retryable `credential_expired` (NF-2026-01174).
- `reviewer_state_unknown` carries `state_unknown_cause`, the exception class name behind it (NF-2026-01164).

### Changed

- The finding-disposition entry points moved into `process_launcher_accept_review.py`, so `process_launcher.py` is back under its size ratchet; the OS-dependency boundary and four stale test expectations hold again (NF-2026-01176, NF-2026-01179).

## [0.12.12] - 2026-10-01

### Fixed

- The NeedFix header card reports the store's real active and stored counts instead of the length of the 200-row snapshot page; a new additive `stored` field feeds the "stored" label, and `truncated` means only that the items page is bounded (NF-2026-01171).
- A terminal launch failure that changed nothing is recoverable on a clean root: `recover_blocked_rework` proves the request's own worktree untouched against its workspace baseline, refuses untracked files the baseline does not cover, and re-checks a stat fingerprint of the tree under the writer lease without spawning (NF-2026-01160).

## [0.12.11] - 2026-10-01

### Added

- `reject_review` and `recover_blocked_rework` accept an optional `validation_amendment`: validated commands are appended to the card's validation in the same transaction, so a reject reason that demands new evidence is runnable by the next attempt's terminal validation; an over-cap amendment is refused on every branch, including an idempotent replay (NF-2026-01151).

### Changed

- The C/C++ quoted-include seeding moved into `worker_workspace_include_seed.py`, so `worker_workspace.py` is back under the module-size ratchet without raising the limit (NF-2026-01156).

## [0.12.10] - 2026-10-01

### Added

- Converted NeedFix rows get SZZ-style escaped-defect attribution: the lines a fix deleted or modified are blamed back to the accepted card whose sealed receipt promoted them, and tied, mixed or ambiguous blame stays `unknown`; `scripts/needfix_attribution_backfill.py` backfills existing rows (dry-run by default) (RM-2026-00076).

### Fixed

- Concurrent reviewer launches on Windows share one AppContainer profile: `derive_identity` retries a raced `CreateAppContainerProfile` (bounded, with jitter) and falls back to deriving the winner's SID (NF-2026-01096).
- Tests inside the worker sandbox run for real: the symlink capability guard raises an `OSError` instead of `pytest.skip`, so `tmp_path` tests no longer skip silently, and only a real symlink denial is reported as `sandbox_capability_denied:symlink` (NF-2026-01150, NF-2026-01163).
- A read-only worker seat degrades an oversized Context MCP reply to truncated inline content with a typed `spill_unavailable` instead of failing the query; collision and tamper failures stay fail-closed (NF-2026-01162).
- A review lens whose only reviewer hit a process limit gets a fresh reviewer instead of reusing the blind one, and `accept_preview` predicts `reviewer_could_not_inspect:<lens>` with the same classifier `accept_review` uses (NF-2026-01158).
- KB and AI Memory writes fill `created_at`/`updated_at` on legacy schemas with NOT NULL timestamp columns instead of failing the insert; upserts keep `created_at` and refresh `updated_at` (NF-2026-01161).

## [0.12.9] - 2026-09-30

### Fixed

- Code tasks on C/C++ repositories seed the project headers named by angle-bracket `#include <x.h>` directives, resolved against the declared include roots only (NF-2026-01149).
- A Claude CLI launch on the haiku route passes the Claude Code model spelling `claude-haiku-4-5` on `--model`, so it no longer fails with `model_not_found`; every other subsystem keeps the canonical `claude-haiku-4.5` id (AIWORKHUB_01182).
- OpenCode workers can no longer reach the write/patch/multiedit/todo/list builtins, and the `opencode/*-free` route is reported as `opencode_free_tier_client_restricted` instead of disappearing from discovery (NF-2026-01081).
- Rejecting a review also cancels the live auto quality reviewers bound to the rejected request (NF-2026-01087).
- Tests that need symlinks or named pipes carry `requires_symlink` / `requires_named_pipe` markers and skip with `sandbox_capability_denied:<capability>` only where the worker sandbox denies that capability (NF-2026-01138).
- The header manager-chat insight card and its dead dialog path are removed; the sidebar control is the single entry point (AIWORKHUB_01180).

## [0.12.8] - 2026-09-30

### Fixed

- A running reviewer stays visible to lens exclusivity and reuse for its whole life, not only the spawn window (NF-2026-01131).
- A rework launch seeds from the recorded, digest-bound delta artifact first; an emptied predecessor worktree no longer blocks it (NF-2026-01044).
- A supervisor spawn failure reaches the terminal event as the transient `sandbox_spawn_failed` (NF-2026-01136).
- A ranged `read_first` entry (`path:N-M`) no longer fails launch as an unknown path (NF-2026-01137).
- A route whose every recent launch died in the sandbox is marked not launchable, so auto reviewer routing stops picking it (NF-2026-01140).
- Write-path normalization keeps the dot in `.aiworkhub/...` paths, and `reject_review` refuses residual paths that are unsafe or outside `allowed_writes` (NF-2026-00535).
- The forbidden-vs-`allowed_writes` guard no longer fails open on a `.//` or leading-`/` spelling, and a file-valued `allowed_writes` entry no longer covers nested paths (NF-2026-01144).

## [0.12.7] - 2026-09-30

### Fixed

- The SDLC sync opens no case for quality-reviewer cards or for withdrawn tasks that were never accepted, and reports them as skipped (NF-2026-01133).
- Escaped-defect attribution counts only converted NeedFixes and trusts the store-verified `caused_by` regardless of the event window (NF-2026-01134).
- The test stage falls back to the historical accepted-outcome authority when only the live promoted bytes changed since accept (NF-2026-01132).
- A card that task hygiene archives after it was accepted is no longer treated as withdrawn, so its build, test and deploy proofs verify (NF-2026-01135).

## [0.12.6] - 2026-09-29

### Added

- SDLC sweep: the task reconciler records every stage it can prove (plan, design, build, test) for each card, with no manual call, and runs escaped-defect attribution and the control bands once per sweep (RM-2026-00076).
- Deploy and maintain proofs: a card reaches deploy `ready` once a confirmed release receipt's commit holds every file it promoted, and maintain `ready` when deploy is ready, no control band is breached and no open NeedFix names it as the cause (RM-2026-00076).

### Fixed

- A rework overlay rebases the previous attempt's changes onto newer canonical lines instead of reverting them (NF-2026-01113).
- Rejecting a card to `blocked` keeps its sealed rework delta, so a recovered rework no longer fails `required_output_unchanged` (NF-2026-01112).
- A launch without an adapter derives the runner's registered adapter instead of parking the card in `blocked` (NF-2026-01125).
- Supervisor finalization re-reads the on-disk record, and sandbox-denied anchored reads are skipped instead of failing (NF-2026-01107).
- A reconciler lock held by a stale runtime generation hands over to the current runtime (NF-2026-01124).
- Deferred reviewer reuse matches the sealed model and attempt identity (NF-2026-01123).
- Rework cards sort ahead of fresh cards within the same priority (NF-2026-01097).
- The manager semantic edit reads its stdin replacement as strict UTF-8 (NF-2026-01121).
- The SDLC sweep opens its state database through the shared WAL writer instead of a raw connection, and the symlink boundary tests skip only where the OS refuses symlinks.
- The AppContainer persistent-grant test pins the full WRITE_DAC message regardless of how deep the test directory is (NF-2026-01128).

## [0.12.5] - 2026-09-29

### Added

- SDLC control bands: a deterministic detector compares the last 20 decided cards with the 100 before them (first-pass acceptance, review rounds, validation-failed rate) and files a medium NeedFix at 2σ and a high one at 3σ, one per metric, with no model in the loop (RM-2026-00076).
- Escaped-defect attribution: a NeedFix whose fix card was accepted is traced by blame to the accepted card that introduced the defect and linked through a validated, immutable `caused_by` (RM-2026-00076).
- Release receipts: `scripts/release_receipt.py` records each built VSIX (commit, digest, rollback target) and its installed confirmation in the tracked `.aiworkhub/releases.jsonl` (RM-2026-00076).

### Fixed

- A worker contained in an AppContainer can run its card validation in-loop: `validation_run` executes in a separate validation AppContainer instead of refusing, so workers no longer loop blind until post-exit validation (NF-2026-01120).
- The reconciler heartbeat no longer reads as stale: its status temp file is hardened to an owner-only DACL when the inherited one is untrusted, so the durable status is written (NF-2026-01119).


## [0.12.4] - 2026-09-29

### Added

- Automatic cleanup janitor: every done, reject or archive decision queues one per-repository sweep on a background thread. The sweep removes finalized worker worktrees (sealing each rework predecessor's delta first), unreferenced rework deltas, decided attempts' terminal logs, aged process bundles and expired spill payloads. It retires callbacks of decided tasks, archives decided tasks past their TTL, and closes NeedFix whose linked task was accepted. Hints coalesce, and the sweep wakes itself at the next restore deadline.
- `aiworkhub_task_create` takes a declared difficulty (bounded / standard / complex), and the worker's reasoning effort follows it instead of always running at maximum (NF-2026-01101).

### Changed

- The janitor is the single deletion path: the separate accepted-artifact cleanup lane is retired. A step that fails, or an item it cannot delete, makes the sweep report `ok: false` and files one deduplicated NeedFix instead of failing silently.
- A reviewer packet now carries what the reviewer used to fetch turn by turn, so a review is one bounded read pass (NF-2026-01108).

### Fixed

- The automatic review chain reuses a usable or running reviewer for the same target, claim epoch and lens instead of launching a duplicate (NF-2026-01064).
- The retention test fixtures no longer need local git transport, so validation runs inside the worker sandbox (NF-2026-01116).

## [0.12.3] - 2026-09-28

### Changed

- A rework round is reviewed on the hunks that changed since the predecessor round: the candidate carries a sealed rework delta, and a lens that already judged the predecessor reviews only those hunks instead of the whole candidate. An unreadable or partial delta falls back to the full review surface with a recorded reason (NF-2026-01093).

### Fixed

- The manager's rework amendment is sealed into every reviewer lens packet, so the reviewer judges the candidate against the amended contract instead of the original card (NF-2026-01086).

## [0.12.2] - 2026-09-28

### Fixed

- Manager AI Memory search and writes repair a missing `memories_fts` index in place without losing rows, so a legacy or half-migrated store no longer fails the worker's mandatory AI Memory call with `fts_unavailable` (NF-2026-01083).
- A stale Manager Console session no longer holds the manager seat: bootstrap reports the calling chat's own route, task creation stops stamping the expired session as callback origin, and wake never starts on it (NF-2026-01078).
- Semantic edit numbers lines on `\n` only, so a range from Source Graph, git or an editor selects the same text in files holding bare CR, U+0085 or U+2028; a junction path component is refused like a symlink (NF-2026-01077).
- A reviewer spends a submit attempt only on its own rejected submission, never on a supervisor persistence fault (NF-2026-01074).
- Source Graph directory diff reports edits that differ only in invalid UTF-8 bytes as binary and names the correct side of a skipped file (NF-2026-01079, NF-2026-01085).
- The runtime symlink escape test skips only when the symlink privilege is missing, so the AppContainer validation lane no longer fails it (NF-2026-01071).

## [0.12.1] - 2026-09-28

### Added

- Source Graph directory diff core: compares two directory trees, classifies each file as added, removed, modified or renamed, and emits bounded unified-diff hunks plus per-symbol body changes (RM-2026-00071).
- A language-neutral `custom_validation` card template and host-toolchain trust for every Source Graph language family, so cards can be created and validated in all of them (NF-2026-01072 parts A and C).
- Reviewer ingest resolves findings through the index-proven symbol resolver; overbuild findings bind to indexed symbols and the reviewer prompt covers every lens item in one pass (NF-2026-01065, NF-2026-01057 part 1).

### Fixed

- Reviewer findings that contain U+2028, U+2029 or U+0085 are durable: the audit ledger splits on the line-feed character only, and rework overlays count lines the way the AST does (NF-2026-01076).
- One live reviewer per lens, with liveness taken from the launcher's per-event rule (NF-2026-01058, NF-2026-01069).
- Rework sealing reports `RuntimeTempError` as a recovery error, never a raw temp failure (NF-2026-01070).
- Validation records carry a bounded candidate-authority reference (NF-2026-01060 part A).
- Relinking a NeedFix with a verified integrated commit resolves it (NF-2026-01062).
- The GLM bridge over VS Code LM orders no-progress events correctly and rejects oversized tool input cleanly.
- The extension webview suite passes again, and `*.css` is pinned to LF so fresh worktrees match the suite's markers.
- AppContainer-lane symlink and launcher tests skip only on the measured missing capability (NF-2026-01071).

## [0.12.0] - 2026-09-27

### Fixed

- The Windows AppContainer git helper temp directory no longer uses 8.3-shaped path components, so in-container `git init` stops failing with rc=128 on the traverse-only sandbox root (NF-2026-01053).

## [0.11.99] - 2026-09-27

### Fixed

- Reading NeedFix reconciles explicit `Resolves: NF-YYYY-NNNNN` trailers on HEAD-reachable commits into verified resolution, so hand-integrated fixes close without manual transitions; a git timeout falls back to a bounded newest window and a held database write keeps the watermark for the next read (NF-2026-01048).
- Linking a NeedFix to an existing task with a verified integrated commit resolves it and reports `resolved: true` on the first link; active NeedFix state is derived from the linked card (NF-2026-01048, NF-2026-01049).
- Source Graph `bodygrep` searches the inner text of a quoted phrase instead of falling back to a token scan (NF-2026-01051).

### Performance

- The declared-invariants gate parses each module once and shares one scan per check, cutting a card validation from about 111 s to about 33 s (NF-2026-01052).

## [0.11.98] - 2026-09-27

### Fixed

- Contained Claude workers on Windows get the PowerShell tool instead of a Git Bash that cannot start inside the AppContainer; every Bash deny has a PowerShell mirror and recursive PowerShell discovery stays denied (NF-2026-01043, NF-2026-01046).
- Contained validation reads a host-owned tree-sitter grammar mirror under `.aiworkhub/runtime/tree-sitter-cache` instead of the per-user cache on C:, with a read-only grant scoped to that mirror (NF-2026-01042).

## [0.11.97] - 2026-09-27

### Fixed

- A VS Code LM credit-limit refusal opens that route's circuit until its reset, so unpinned launches stop re-picking an exhausted route (NF-2026-01036).
- Accept review's seam guard is green again: `_accept_manager_identity` is declared as an accept-review local name.
- A template card created with a validation override keeps the repository package gate (NF-2026-01041).
- Provider-output failure classifiers move out of `process_launcher` into their own module; the module size ratchet is back to 14148 (NF-2026-01041).
- Test suites follow their contracts: AppContainer sandbox-root grants (NF-2026-01039), the paged review packet, the codex stdin prompt, and LSP symlink tests that skip only when the symlink privilege is missing (NF-2026-01042).

## [0.11.96] - 2026-09-27

### Fixed

- The Windows AppContainer validation lane keeps `git` on `PATH`; only the interactive agent lane drops Git Bash, so candidate tests that spawn `git` stop failing in-container (NF-2026-01037).
- A NeedFix can link a superseded card when its fix is a commit verified on `HEAD` (`integrated_commit`), closing NeedFixes whose fix was integrated by hand (NF-2026-01030).
- Accept evidence `verified_by` names the resolved manager instead of a hardcoded provider (NF-2026-01038).
- Sparse worker checkouts follow `importlib` dynamic imports and module-file siblings (NF-2026-01024).
- Supersede/archive receipts are bounded, the quality-review packet is paged under the host inline limit, semantic edit refuses drive-qualified and UNC paths, and policy files are pinned to LF so autocrlf worktrees stay byte-exact (NF-2026-01028/01029/01033/01034).

## [0.11.95] - 2026-09-27

### Fixed

- Upgrade garbage collection accepts worker workspaces left under the pre-0.11.94 repository-namespaced `%TEMP%` root, so rework relaunches and the legacy drain are no longer refused with `gc_workspace_shape_mismatch`.
- Source Graph repairs a damaged full-text index in place instead of staying stale.
- Terminal failures keep their measured launcher and sandbox classes instead of collapsing into `runtime_error`.
- OpenCode configuration, TOML quoting and protocol line coercion each have one owner again, clearing the copied-helper drift on main.

## [0.11.94] - 2026-09-27

### Fixed

- Windows AppContainer worker sandboxes live inside the repository under `.aiworkhub/runtime/worktrees` and are reached through a per-logon drive letter, so a worker launch no longer writes permissions on the user profile or `%TEMP%` and needs no elevation.

## [0.11.93] - 2026-09-27

### Fixed

- A Windows AppContainer worker launch and close no longer walk the whole user profile. The traverse permission on each parent folder is written to that folder alone and keeps its protection and inheritance state, so a close takes milliseconds instead of minutes to hours.

## [0.11.92] - 2026-09-26

### Fixed

- The manager route panel shows the active Manager Chat session, model and backend instead of a pending Codex thread.

## [0.11.91] - 2026-09-26

### Fixed

- Callbacks are delivered to both the Codex or Claude thread and the active Manager Chat session. A chat session alone can own a callback task.

## [0.11.90] - 2026-09-26

### Added

- Manager chat shows thinking and tool calls while a turn is running, and has a reasoning-depth control.

## [0.11.89] - 2026-09-26

### Fixed

- A callback-required task can be created from Manager Chat when an active mls- session is selected. A Codex thread UUID is no longer required for that seat.

## [0.11.88] - 2026-09-26

### Fixed

- Enabling an OpenCode model lifts the hidden vendor-adapter gate that snapped the toggle back off. A late settings snapshot no longer redraws a newer toggle.

## [0.11.87] - 2026-09-26

### Fixed

- Manager chat binds the selected model to its own CLI. Opening the chat no longer attaches an old session.

## [0.11.86] - 2026-09-26

### Changed

- Manager chat lists models, not providers. Choosing a model binds that session to the CLI that can run it.

## [0.11.85] - 2026-09-26

### Fixed

- Manager chat provider and model selection is no longer overwritten by the active session.

## [0.11.84] - 2026-09-26

### Changed

- Manager sessions are not owned by a provider. Any selected model attaches to the same session.

## [0.11.83] - 2026-09-26

### Changed

- Manager chat drops the in-chat task board. Sessions are filtered to the selected backend, and an unwanted session can be deleted.

## [0.11.82] - 2026-09-26

### Added

- Manager chat restores the last session, starts the first session from the selected model, and keeps callbacks and Context Graph turns on the active session.

## [0.11.81] - 2026-09-26

### Fixed

- A dotted or relative Python import binds to the one indexed module or symbol it names. Bare imports such as os and ast stay unbound.
- A Python annotation binds to the one same-file type or the one imported symbol of that name. Builtin names such as str stay unbound.

## [0.11.80] - 2026-09-26

### Fixed

- JavaScript member calls such as document.createElement no longer bind to a same-file helper just because the name matches.
- A JavaScript callTool of an exact aiworkhub_ tool name binds to the one Python function that tool registry names.

## [0.11.79] - 2026-09-26

### Fixed

- Source Graph health names a Python/JavaScript call boundary that has edges on both sides and none between them, instead of reporting that gap as healthy silence.

## [0.11.78] - 2026-09-26

### Fixed

- An AppContainer overlay base is copy-pinned when a hardlink fails with EXDEV, so a later canonical republish does not kill the overlay.
- AppContainer launches drop Git bash from PATH and set the shell to PowerShell, because msys cannot create objects in \\BaseNamedObjects.

## [0.11.77] - 2026-09-26

### Fixed

- The VS Code LM edit bridge accepts a one-line range given as a decimal string, and `action`/`path` aliases, instead of rejecting the stage as `range_invalid` before the worker runs.

## [0.11.76] - 2026-09-26

### Fixed

- Manager Chat ships as a persistent sidebar beside the dashboard.
- One-line semantic-edit ranges and decimal string line numbers are accepted.
- Windows validation-only replay accepts the configured temp worktree root.
- AppContainer launch does not write a DACL on C:\Users.
- A recovered pending card can be rerouted without a review-rejection receipt.
- A truncated bodygrep resumes from its own next_cursor.
- Impact keeps a symbol's recorded callers when the file sample is full.
- Zero-precision Python crashes findings stay advisory and cannot gate acceptance.
- A too-long validation temp is rebound so the nested LSP helper cwd fits CreateProcess.

## [0.11.75] - 2026-09-26

### Fixed

- VS Code LM workers fail closed after six Source Graph queries without an
  edit, even when each query is different. A successful worker semantic edit
  resets that budget.

## [0.11.74] - 2026-09-25

### Fixed

- VS Code LM workers no longer burn the full agent turn budget on repeated
  line-1 semantic-edit pins or invalid JSON. A third line-1 pin, or a second
  invalid JSON reply, fails closed. Worker semantic edit prepare/apply stays
  on the worker editor and is not rewritten onto the manager tools.

## [0.11.73] - 2026-09-25

### Fixed

- Node validations inside the Windows AppContainer no longer hang or fail on
  ancestor access: every `node` command gets `--preserve-symlinks
  --preserve-symlinks-main` (realpath otherwise lstat's `C:\Users` and fails
  EPERM), and `node --test` runs in-process (`--test-isolation=none` on
  >=23.6, `--experimental-test-isolation=none` on 22.8-23.5) because libuv
  spins forever when `CreateNamedPipe` is denied (NF-2026-01009).

## [0.11.72] - 2026-09-25

### Fixed

- Kilo/Grok AppContainer launches provision the request-local XDG state leaf
  before startup and grant only bounded, revocable access below the trusted
  user-temp authority.
- Request-scoped AppContainer traversal no longer reaches repository, profile,
  drive-root, or other protected ancestors, and symlink/junction escapes are
  rejected before directory creation.

## [0.11.71] - 2026-09-24

### Fixed

- VS Code LM workers stop repeated unchanged Source Graph discovery before the
  broad turn limit, reuse one compact typed duplicate receipt, and reset only
  after a real edit or material query-boundary change.

## [0.11.70] - 2026-09-24

### Fixed

- Native OpenCode 2 workers route Bun temporary files into the request-local
  AppContainer temp authority, avoiding package-temp `lstat EPERM` failures.
- The canonical module-size invariant passes at its existing threshold.

## [0.11.69] - 2026-09-24

### Added

- Manager Chat starts on first send by selecting one configured, policy-authorized
  manager route; explicit Start remains authoritative and concurrent sends stay
  single-flight.
- Source Graph's canonical LSP acceptance path and focused delta review are
  wired into the reviewed runtime.

### Fixed

- Windows AppContainer workers use request-local user temp worktrees and Kilo's
  exact XDG state leaf is created and granted before launch, removing the
  pre-provider `EPERM realpath` failure.
- Development Rules reports context-applicable rules as applicable instead of
  mislabeling them as resolved work.

## [0.11.68] - 2026-09-23

### Fixed

- A quoted `#include` never refuses a C/C++ card launch. The seeding preflight
  refused every card whose headers live under a nested include root (for
  example `src/cpu/include`) with `local_quoted_include_unresolved`, although
  the compiler resolves those includes itself. Headers are now found through
  the repository's tracked files at `<dir>/<target>`, and an include that
  resolves nowhere (generated, system or build-provided) is skipped;
  untracked files, absolute and `..` targets and symlinks are still never
  seeded.

## [0.11.67] - 2026-09-23

### Fixed

- The Manager panel runs on Codex. Start refused every model the picker
  discovers from the Codex CLI; a second message could not resume the
  conversation (`--ephemeral` kept no session, and `codex exec resume` refuses
  `-s` and `-C`). A model the CLI itself offers is accepted, the session is
  kept, and the resume command uses only the flags `resume` accepts
  (RM-2026-00067).

## [0.11.66] - 2026-09-23

### Changed

- CLI model lists are discovered instead of hardcoded. Codex models come from
  the Codex CLI's own model cache, so a model Codex adds appears by itself.
  Claude models are the CLI's own aliases (opus, sonnet, haiku, fable),
  labelled with the exact version each alias ran on last, while the alias
  itself stays the launched value so a CLI update moves to the newest model
  on its own. The Manager panel shows these labels (RM-2026-00067).

### Fixed

- The manager-loop gate tests no longer start a real manager CLI session when
  the suite runs under a verified manager identity.

## [0.11.65] - 2026-09-23

### Fixed

- The Manager panel's claude_cli session can use the AIWorkHub manager tools.
  It was refused `aiworkhub_manager_bootstrap` ("permission denied: don't ask
  mode") because the manager seat reused the worker's tool allowlist; it now
  allows Read, Bash and the AIWorkHub MCP server and keeps the raw-discovery
  and raw-editor denies (RM-2026-00067).
- The Manager transcript no longer shows a message twice when the status reply
  and the poll timer fetch the same events.

## [0.11.64] - 2026-09-23

### Added

- The Manager panel's model list fills itself from the repository's enabled
  models for the chosen backend; pick one instead of typing it.

### Fixed

- The Manager panel's loop can now write and launch. The dashboard's MCP child
  is read-only by design, so every loop write (Context Graph turn event,
  rotation handoff) failed with `write_gate_closed`. The loop now runs in its
  own MCP child with both gates enabled, spawned only when the owner presses
  Start and stopped on Close; the dashboard child stays read-only.
  `aiworkhub_manager_loop_start/send/rotate` refuse without the launch and
  write gates (RM-2026-00067).

## [0.11.63] - 2026-09-23

### Added

- **Manager chat panel.** The dashboard has a Manager panel: pick a backend
  (`claude_cli`, `codex_cli`, `opencode_cli`) and a model, start a session and
  talk to the manager; the transcript streams assistant text, tool calls,
  callback wake-ups and errors, rendered as text only. It runs on six new
  verified-manager MCP tools (`aiworkhub_manager_loop_start/send/rotate/status/events/close`);
  a turn runs in the background and a second message while one runs is
  refused, never queued (RM-2026-00067).
- **Callbacks wake the manager by themselves.** While a manager loop session
  is active it becomes the repository's callback consumer: each review or
  terminal callback starts a turn through the same lease/ack outbox, acked
  only after the turn has started, with an hourly cap on automatic turns.
- The cost ledger reports Claude Code's own manager and subagent usage from
  its transcripts (usage numbers only, never message content), in a bounded
  `claude_code_sessions` section.
- Compact defaults for `environment_preflight`, `task_show`,
  `agent_task_status` and `manager_workforce_rank`: on this repository the
  preflight summary went from 37.5 KB to 7.3 KB and the workforce rank from
  192 KB to 10.7 KB; the exact payload stays one `detail=` call away.

### Fixed

- A validation-only replay now judges mandatory outputs by the predecessor's
  verified hashes, so a card whose validation failed only for an environment
  reason can be recovered without re-running the model (NF-2026-00966).
- Source Graph's LSP enrichment no longer holds the index open across a
  language-server round trip, which blocked publishing the next generation on
  Windows (NF-2026-00038).
- A GLM reviewer that answers in prose gets one corrective turn instead of
  failing the required correctness review outright (NF-2026-00968).
- Preflight reports the declared and the resolved provider binary apart
  (NF-2026-00030).

## [0.11.62] - 2026-09-23

### Fixed

- **Rework launches work again on Windows** (NF-2026-00042). The worker prompt
  rode the command line (`claude -p <prompt>`, a trailing positional prompt for
  `codex exec`), and `CreateProcessW` accepts at most 32767 characters. Initial
  prompts fit; a rework prompt, which adds the review feedback and crash-retry
  evidence, did not, so every rework died before the model ran — measured as
  `command_line_too_long:41773`. `claude_cli` and `codex_cli` now read the
  prompt from stdin: the launcher hands it to the supervisor on the
  supervisor's own stdin, never through a file or a metadata record, and the
  supervisor writes it to the worker and closes it. A 40,000-character prompt
  now needs a 1,491-character command line. The manager CLI backend delivers
  its turns the same way.

## [0.11.61] - 2026-09-23

### Added

- **The manager seat can launch on Windows.** `runtime_adapters.build_manager_command`
  is the host-side launch plan for the owner's own manager seat: the same argv,
  model and stream format as a worker's plan, without the Windows refusal that
  keeps a worker's native CLI inside AppContainer. The manager CLI backend
  plans every turn through it, and an AST test pins it to that one caller so no
  worker path can reach it (NF-2026-00963).

### Fixed

- Windows: an AppContainer launch failure now names its cause. The error
  carries the Win32 code and its symbolic name (for example
  `ERROR_INVALID_PARAMETER`), the executable, the command-line and
  environment-block lengths, the argument count and the working directory — as
  text and as attributes, and never an argument or environment value, which
  carry the prompt and credentials. A command line longer than the 32767
  characters `CreateProcessW` accepts is refused as `command_line_too_long:<n>`
  instead of failing opaquely (NF-2026-00042, diagnosis step).
- Windows: the AppContainer validation lane no longer fails every card that
  runs `tests/test_windows_appcontainer.py`. Seven tests need host Win32
  privileges the container does not have; they now skip there with a named
  reason, detected from the process token (`TokenIsAppContainer`), and stay
  mandatory on a host run (NF-2026-00964).
- Source Graph no longer indexes nested linked git worktrees (a directory whose
  `.git` file points at `…/worktrees/<name>`) as source, which had doubled every
  result in a repository holding another tool's worktree. Submodules, and a
  root that is itself a linked worktree, stay indexed.

## [0.11.60] - 2026-09-22

### Added

- **Manager agent loop core** (`src/aiworkhub/manager_loop.py`), the
  provider-neutral half of the AIWorkHub-owned manager loop: a persisted
  `ManagerSession` with a bounded JSONL event log, the `ManagerBackend`
  protocol a provider adapter implements, a bounded and deterministic
  rehydration `BriefBuilder` (handoff, open cards, state, context, rules), and
  a `ManagerOrchestrator` that keeps one active session per repository and runs
  one turn at a time — both refused with a named error, never queued. Rotation
  asks the model for a handoff and falls back to a mechanical one built from
  the event log; the backend and model may change between sessions because all
  state lives in the stores. Nothing imports the module yet: the server
  surface, callback consumption and the dashboard chat panel are the next
  cards.

### Fixed

- A validation-only replay grant is now honoured from **any** verified manager
  route, not only `codex`. `launch_replay_guard`, `process_launcher` and
  `task_engine` share `core.VERIFIED_MANAGER_ACTORS`, so a Claude manager's
  recovery of a blocked card no longer fails with
  `validation_only_replay_actor_mismatch`.

### Changed

- The shared development assets — roadmap, NeedFix backlog, tool recipes,
  skills, KB, AI memory and the repository config — are tracked in git, so a
  clone carries them. Because each install allocates ids independently, a host
  that already has records merges them row by row (colliding ids are
  renumbered) instead of checking the databases out over its live ones.

## [0.11.59] - 2026-09-22

### Fixed

- Windows: native `claude_cli` workers now run inside their repo-scoped
  AppContainer with their worker tools, measured on a real Windows 11 host
  (NF-2026-00025, NF-2026-00033, NF-2026-00034).
  - **Process creation.** `CreateProcessW` failed with `ERROR_ENVVAR_NOT_FOUND`
    (203), because the sanitized child environment had no `LOCALAPPDATA`.
    `launch_appcontainer` now supplies it at the one chokepoint that every
    AppContainer launch shares.
  - **Filesystem access.** The container SID gets explicit grants and nothing
    broader:
    - read/execute on the provider CLI install, as a persistent and idempotent
      grant;
    - modify on the per-request worktree, home and temp, including the
      protected directories AIWorkHub creates inside them. These are revoked on
      close by removing only this SID's entries.
    - A grant is refused for UNC or device paths, reparse points, drive roots,
      the user profile and AppData roots, the user temp directory, and anything
      inside the Windows or Program Files trees.
    - An npm `.cmd` shim runs through its native `.exe` target, which must lie
      strictly inside the shim's `node_modules`.
  - **Network.** Worker launches get outbound internet only (`internetClient`),
    with no inbound listening and no private network. Validation launches get
    no network. `windows_confinement_report()` states this split.
  - **Worker tools.** The worker MCP server runs on the host, reached through a
    per-request named pipe:
    - Only this container's SID can open the pipe, and it serves only a process
      in this launch's own job.
    - Inside the container, a System32 PowerShell shim relays stdio to the pipe.
    - The host server starts from a directory the container cannot write. It
      runs with `-P -s` and `PYTHONSAFEPATH`, inherits no `PYTHON*` variables,
      and is refused if a probe finds a container-writable directory on its
      `sys.path`.
    - Every file it reads for authority lives in a directory withheld from the
      container.
  - **Validation.** Validation commands run inside the container, read-only and
    offline, with Python from the canonical repository's venv. An interpreter
    or `pyvenv.cfg` the container can write is refused. A persistent read grant
    counts as satisfied when an ALL APPLICATION PACKAGES allow ACE already
    covers it, with deny ACEs honored in order. AIWorkHub never adds that ACE.
  - **Mid-turn validation.** For a contained worker, the host-side server
    refuses `aiworkhub_worker_validation_run`, because running candidate code
    there would bypass the sandbox. Post-exit validation still runs inside the
    container (NF-2026-00035).
- Windows AppContainer validation now runs a card's declared commands
  (NF-2026-00040). On the first real `claude_cli` card, every validation had
  failed inside the container.
  - A lane-derived `sitecustomize` answers the container's denied stats, and
    the `0o700` mkdir that CPython 3.12.4 creates with a protected DACL.
  - The lane grants the venv's `Scripts` directory read-only, so tools such as
    ruff resolve.
  - `git diff --check` runs on the host, from a verified worktree admin record,
    with every execution path disabled: no hooks, fsmonitor, textconv,
    ext-diff, global config or pager, and attributes read from `HEAD`.
  - Before git starts, the host holds and walks the candidate worktree and
    refuses any junction, symlink or hard link, so the candidate cannot
    redirect git to read outside it. File-content echo is dropped from git's
    output.
- Semantic edits hold the whole directory chain open while they read and write,
  so a junction planted in the worktree cannot redirect an edit outside it.
- C/C++ repositories: quoted includes resolve against the conventional
  `include/` and `src/` roots. A header that is genuinely missing still fails
  closed. `cmake` and `ctest` are trusted validation executables.
- `aiworkhub_task_recover_blocked_rework` works on Windows.
  - It used to probe worker pids with `os.kill(pid, 0)`. On Windows that raises
    `[WinError 87]` for an exited pid, and without a console it terminates the
    process.
  - Recovery, the Source Graph LSP child check and the recipe helper now use the
    shared liveness probe, which sends no signal.
  - An OS error from recovery now names its operation and path
    (NF-2026-00031).
- Quality-reviewer prewarm can no longer wedge the launch queue until a server
  restart (NF-2026-00027).
  - A started prewarm expires after the preparation stall ceiling.
  - A failed build always publishes a terminal phase.
  - Concurrent prewarms queue behind a capacity derived from the core count.
  - On Windows, a reviewer terminal intent can no longer settle twice.
- `aiworkhub_dispatcher_health` reports `manager_inbox_no_live_delivery`, with
  the backlog count, when callbacks wait in a manager inbox that nothing
  delivers. It gates nothing (NF-2026-00029).
- The reconciler backs off standby lock retries to a 5 s cap (NF-2026-00028).
- VS Code LM workers:
  - A worker can read its declared writable files during forced staging
    (NF-2026-00023).
  - A tool name that is not allowlisted gets one correction instead of failing
    the request (NF-2026-00032).

### Known issues

- Python validation inside the AppContainer needs the base interpreter to be
  readable by ALL APPLICATION PACKAGES. Most installs need nothing:
  - A per-user install, uv, pyenv-win or conda under the profile is granted
    automatically.
  - An install under Program Files, including the Microsoft Store Python, is
    readable by default and gets no grant at all.
  - Only an admin-owned directory outside Program Files, such as
    `C:\Python312`, needs a one-time elevated
    `icacls "C:\Python312" /grant "*S-1-15-2-1:(OI)(CI)(RX)" /T`. The launch
    error now names that exact command. A card still shows only
    `worker_failed`, though (NF-2026-00039).
- Only `claude_cli` is bridged. `opencode_cli`, `codex_cli` and the Copilot CLI
  adapters still start their worker MCP server inside the container, where it
  cannot read the state it needs.
- Host-side reads of worktree files outside semantic edit are checked for
  containment only when the path is resolved. Hard links are not yet refused
  (NF-2026-00036).
- On Windows, two `test_source_graph_lsp_integration.py` concurrency tests fail
  with `PermissionError` (NF-2026-00038). The npm-prefix seeding test
  (NF-2026-00024) and the preflight cooldown test (NF-2026-00037, timing) are
  also known Windows gaps.

## [0.11.58] - 2026-09-21

### Changed

- An SDLC case stage can no longer be recorded `ready` on a caller's say-so
  (NF-2026-00945). `ready` for Plan, Design, Build and Test is accepted only
  when the server proves it, read-only and bounded, from this repository's own
  canonical receipts, and the resolved evidence is stored with the stage
  receipt. Plan needs the case's bound task to exist, not be withdrawn and carry
  an objective. Design needs that task's contract to be falsifiable
  (acceptance criteria, validation commands and, unless read-only, a write
  scope); the task's content identity becomes the versioned design. Build needs
  a `review_ready` candidate sealed by the current claim against exactly that
  design, with its attempt bundle, terminal process event, semantic-edit ledger
  and effort/context receipt verifying or verifiably not owed. Test needs the
  sealed validation evidence to re-derive to the stored passing verdict and the
  coordinator's accepted-outcome receipt for that same candidate to validate and
  re-hash its promoted paths. The payload supplies only the Plan and Design
  content and, for Build and Test, `task_id`, `request_id` and `claim_epoch`
  pointers that must equal what the stores say; verdict-shaped keys such as
  `passed`, `verdict` or `sha256` are refused. Whatever the server cannot prove
  is refused with a typed `stage_evidence_refused:<stage>:<code>` reason and a
  next action.
- A recorded `ready` receipt is re-proven on every read. A receipt written
  before this gate, one whose stored evidence no longer hashes or re-derives,
  and one whose predecessor stage is no longer proven stay visible for audit but
  read as `unknown` with a reason. A case's `cycle` is `complete` only when all
  six stages are proven now.
- Deploy and Maintain remain explicit refusals rather than evidence gates. The
  SDLC Deploy and Maintain gates do not yet consume canonical deploy target
  allowlist, release/build provenance receipt, install receipt, rollback
  receipt, deploy approval policy, deployed release identity, observed outcome
  metrics or control-limit policy, so `ready` for either stage is refused with
  each missing producer named and is never inferred. `not_applicable` is
  refused the same way until a canonical policy registry exists, and a
  previously recorded `not_applicable` receipt reads as `unknown`. Until the
  gates consume that proof a case's `cycle` cannot report `complete`.

### Fixed

- The isolated launch now puts the OpenCode worker's request-local `awh` MCP
  config into the worker's own process environment (NF-2026-00919).
  `launch_isolated` derives it from the worker MCP runtime already generated for
  the request, spells it for the selected sandbox (mount aliases under
  bubblewrap, real host paths under Landlock and Windows AppContainer) and sets
  it as `OPENCODE_CONFIG_CONTENT`, with project-level OpenCode config disabled
  (`OPENCODE_DISABLE_PROJECT_CONFIG=1`); nothing is written to disk and no
  global OpenCode config is touched. The contract fails closed: a config that
  does not meet it refuses the launch before any supervisor or worker process
  spawns and records the launch failure with a typed
  `opencode_worker_mcp_config_<cause>` reason, an infrastructure fault rather
  than a model-quality failure. The config must be exactly the `awh` server plus
  the worker permission contract (deny by default, only the `awh` worker tools
  allowed); its `environment` may carry only the request's own binding
  variables, never a provider credential or another inherited variable; it is
  bounded to 16 KiB of ASCII JSON; and the generated source it is read from must
  be a regular, non-symlinked, current-user-owned file beneath the request HOME
  whose request, repository and audit paths match the launch. Under AppContainer
  the launch argv passes through only when the confinement is reported available
  (otherwise the launch is refused, never run unconfined), and a
  validation-shaped request is refused there. This is launch wiring only:
  whether a live OpenCode/Muse worker then connects to `awh` is not measured in
  this release (below).

### Not in this release

- Live OpenCode/Muse worker qualification and Windows runtime qualification.
  The launch wiring above is covered by unit and integration tests that run the
  real `launch_isolated`, worker config provisioner and `sandbox_argv`, with the
  task store, git and the supervisor spawn replaced by stand-ins. The Windows
  AppContainer cases fake the host platform and the Win32 probe, and a fake
  Win32 API checks that the AppContainer launcher passes the environment to the
  child unchanged. No live OpenCode/Muse worker was run against the delivered
  config and nothing was run on a real Windows host, so both remain unmeasured.
- Evidence gates for Deploy and Maintain: the SDLC gates do not yet consume the
  canonical deploy, release and outcome proof those stages would need, so only
  the first four SDLC stages are gated.
- LSP index integration, the OpenCode manager callback, the full stage-gated
  Playbook lifecycle, and portable `.aiworkhub` data are pending and not shipped
  here. No reasoning-quality improvement is claimed: causal reasoning-quality
  measurement remains incomplete, and inferred successor progression is still
  pending.

## [0.11.57] - 2026-09-21

### Fixed

- A reviewer or rework Source Graph overlay partition now pins the exact base
  index generation it was built against (NF-2026-00946). The canonical base is
  published by atomic replacement, so a marker that named only the canonical
  path let every ordinary publication break every in-flight reviewer/rework
  overlay. The marker now records the base generation's device, inode, size and
  `mtime_ns` and pins that generation by hard link beside the partition (never
  a copy or a content hash); reads compose with the pinned generation and verify
  its identity, so a newer canonical generation never leaks into a sealed
  review and a replaced or mutated pin fails closed. Where hard links are
  unsupported the marker records that, and a later base shift fails with an
  explicit `composed_base_shifted_unpinned` reason. Pins no partition
  references any more are pruned on the next marker write, and the partition
  build report carries `base_pin` and `pin_seconds`.
- A manager can reroute a retained candidate after a zero-delta launch failure
  that `recover_blocked_rework` already moved back to pending (NF-2026-00778).
  In that shape (a rejected sealed candidate, then a claim that failed at
  launch, e.g. on provider authentication, before any model work) the recovery
  drops the launch reservation and writes no transient retry, so the
  authenticated reroute was previously lost. Authority is the newest task-bound
  canonical `claim_start -> launch_failed -> blocked_rework_recovery` chain,
  matched field for field against the card's recovery and retained-predecessor
  identity, plus the process ledger proving the failed request ended
  `launch_failed` with zero changed paths on this runner. Card fields alone are
  never authority, and any later lineage event, including the reroute itself,
  makes the authorization stale, so it is one-shot.

### Not in this release

- LSP index integration, OpenCode manager callback and OpenCode/Muse worker
  qualification, the full stage-gated Playbook lifecycle, and portable
  `.aiworkhub` data are pending and not shipped here. No reasoning-quality
  improvement is claimed: causal reasoning-quality measurement remains
  incomplete, and inferred successor progression is still pending.

## [0.11.56] - 2026-09-21

### Changed

- The sealed-delta verifier that rework materialization already used is now the
  write-free `verify_rework_delta_artifact`, which authenticates a sealed delta
  and returns its exact plan; `materialize_rework_delta_artifact` delegates to
  it. Recovery therefore authenticates a collected candidate with the same
  verifier a successor materializes through.

### Fixed

- Explicit manager recovery of a blocked task (`recover_blocked_rework`) can now
  recover a timed-out candidate whose worktree retention already collected,
  from the delta sealed when the attempt terminated (NF-2026-00594). Only a
  truly absent worktree lets that delta stand in for it, and only when its
  descriptor binds this exact repository, task, request and claim epoch to an
  intact, non-symlinked artifact directly beneath the runtime's `rework_deltas`
  directory whose packet holds exactly the terminal's hash-pinned changed
  paths. Recovery then pins the descriptor on the successor's rework
  predecessor, so the existing materializer restores the sealed bytes instead
  of regenerating them. A present, dangling, symlinked or foreign worktree path
  keeps every retained-worktree check; a tampered, missing, foreign or
  mismatched delta fails closed with a typed `retained_terminal_candidate_*`
  reason and leaves the task unchanged; and the clean-root escape refuses
  (`clean_root_rework_sealed_delta_available`) rather than discard authenticated
  sealed bytes.

### Not in this release

- LSP index integration, the OpenCode manager callback, provider-neutral
  completion of the stage-gated Playbook, Muse worker qualification, and
  portable `.aiworkhub` data are pending and not shipped here. Inferred
  successor progression and causal reasoning-quality measurement also remain
  incomplete.

## [0.11.55] - 2026-09-21

### Added

- The Roadmap list and detail dashboard views carry a server-side `current_wave`
  projection: the one in-progress wave with declared goals and the highest
  target version, with each goal checked only when all of its exact tasks are
  finished. Truncated, ambiguous, unversioned, goal-less or malformed Roadmap
  evidence yields a typed `UNKNOWN` with its reason instead of a guess, and the
  projection flags a wave whose target the installed version has passed while
  goals are still unchecked.
- `aiworkhub_task_create` and `aiworkhub_task_create_from_template` accept an
  optional exact `wave_goal_binding` (`roadmap_id`, `goal_id`,
  `predecessor_task_id`) that makes the new card that goal's current task in
  place of its predecessor. The binding is stored on the card, refused up front
  when it cannot apply, applied to the Roadmap once, and repaired by the
  reconciler when writes are enabled and the Roadmap write was interrupted. It
  is never inferred from a title, topic, version suffix or prose.
- The reconciler completes an in-progress wave only when every numbered
  acceptance criterion is mapped to a goal and every exact current task of
  every goal is canonically accepted with its own verifier receipt. Pending
  work leaves the wave in progress; missing, archived, blocked, superseded or
  unverified evidence yields a typed `unknown`. The single transition is
  write-gated, refused if the wave's goals or criteria changed after the
  verdict, records the accepted receipts, and never reads an installed or
  released version.

### Changed

- The dashboard wave mini-roadmap popup takes its wave, target and per-goal
  verdict from the server's `current_wave` projection instead of ranking
  Roadmap rows itself. It shows the installed version and the wave's target
  separately (marking a passed target overdue), never checks a goal the server
  did not, and never counts an archived or stale task row as completion.

### Fixed

- Worker validation sandboxes now seed a repository file that a declared pytest
  module locates by a literal `Path(__file__)`-relative path without importing
  it, plus a JavaScript asset's tracked local `require` targets, so such a test
  no longer fails on a missing asset in a sparse worktree (NF-2026-00551). Only
  git-tracked, non-dot-prefixed files inside the repository are seeded, as
  validation support rather than allowed writes: private state and untracked
  files stay out, a path that escapes the repository or crosses a link fails
  closed, and paths no filesystem can hold are declined instead of raising an
  untyped OS error.

### Not in this release

- Inferred successor progression (a successor takes a predecessor's place in a
  wave goal only through an exact binding that a task declares), the full
  stage-gated Playbook, LSP index integration, causal reasoning-quality
  measurement, and Muse/OpenCode worker qualification remain incomplete.

## [0.11.54] - 2026-09-21

### Fixed

- Authenticated concurrent Source Graph builders now leave the second MCP
  process in standby instead of degrading a fresh canonical index. Retained
  build records preserve the semantic `running` state rather than Linux's
  one-letter process state (NF-2026-00933).

### Not in this release

- Automatic mini-roadmap progression, full Playbook stage gates, LSP index
  integration, causal reasoning-quality measurement, and Muse/OpenCode worker
  qualification remain incomplete.

## [0.11.53] - 2026-09-21

### Added

- Verified worker-attempt receipts now persist the selected reasoning option and
  reported model context capacity. They do not establish provider-internal
  reasoning effort or a causal quality improvement.

### Fixed

- Truncated semantic-review packets tell reviewers to inspect hash-matched
  candidate overlays for omitted hunks, without treating a genuine missing or
  stale overlay as verified evidence (NF-2026-00931).
- Required-output contracts are checked at task creation; terminal failures
  distinguish validation failure from provider timeout, and rate limits have
  a typed event.
- Dashboard snapshots bound their quarantine detail instead of returning
  an unbounded list.

### Not in this release

- The full stage-gated Playbook, LSP index integration, causal reasoning-quality
  measurement, and Muse/OpenCode worker qualification remain incomplete.

## [0.11.52] - 2026-09-20

### Added

- Semantic review scope is bounded to a candidate's exact changed segments:
  reviewer prompts lead with the authenticated changed hunks, then only the
  graph-connected callers and tests the scoped audit lists, then its explicit
  known unknowns. Unchanged, previously-reviewed paths are recognized as
  context rather than new review surface, and missing or stale changed-segment
  evidence fails closed instead of supporting a clean result.
- Source Graph adds a bounded LSP transport with fail-closed definition
  classification (repo-internal, stdlib, dependency, unresolved, ambiguous,
  server-unavailable) over a private workspace. This is the transport
  foundation only; LSP index integration is not included.
- The dashboard wave mini-roadmap renders the current wave's goals as a live
  checklist joined to each goal's task states, instead of a static list.

### Fixed

- Blocked-rework recovery lets a strictly later terminal failure (a newer
  claim epoch) supersede a stale retained predecessor, re-deriving the
  predecessor from the failure's sealed delta instead of inheriting the
  earlier episode's candidate (NF-2026-00515). A predecessor without a
  trustworthy claim epoch is never superseded by failure history.

### Not in this release

- LSP index integration, the full stage-gated Playbook, reasoning matched to
  an accepted outcome, and Muse/OpenCode worker qualification remain
  incomplete. VS Code LM still records only the reasoning option sent and the
  reported context capacity; a sent option is not proof of matched internal
  reasoning effort.

## [0.11.51] - 2026-09-20

### Added

- Repository-bound SDLC cases now have durable stage receipts and MCP read/write
  surfaces, with exact canonical task binding. This is the case protocol
  foundation, not the completed Plan-to-Maintain gate.
- VS Code LM workers now record what reasoning option was actually passed to
  `sendRequest`, the selected model's reported context capacity, and explicit
  unknown/provider-internal state. Durable process-attempt comparison is still
  pending; a sent option is not proof of internal reasoning effort.
- Accepted-task outcome metrics read complete histories for a bounded recent
  cohort and report incomplete and unverified histories separately instead of
  treating a raw event cap as complete evidence.

### Fixed

- OpenCode worker MCP registration uses the bounded `awh` alias and no longer
  leaves a duplicate legacy alias. VS Code LM bridge requests preserve required
  outputs and recover from oversized tool input without falsely losing the
  worker attempt.
- Manager cost-ledger summaries report bounded coverage and unknown-cost truth.
  Source Graph preserves JavaScript/TypeScript call-site byte coordinates for
  subsequent LSP qualification; the LSP resolver itself is not shipped yet.

## [0.11.50] - 2026-09-19

### Added

- CLI worker launches apply the verified reasoning-effort decision and
  record the verified provider/model context window. Effort-control argv
  tokens are emitted only when that decision is APPLIED; context capacity
  is never used to pad the prompt.
- The VS Code LM bridge now receives the authenticated card and publishes
  a reasoning decision plus a model-context receipt. The VSIX host applies
  a declared effort option only when the selected model exposes selectable
  keys that honor the canonical profile; otherwise it records
  unsupported, provider-default, unverifiable or capability-ceiling and
  does not claim an applied value.
- The dashboard identity strip includes a wave mini-roadmap info popup
  for the current in-progress, current or active Roadmap wave.

### Fixed

- Native reviewer retained-stream compaction now also drops
  `assistant.reasoning_delta` ticks, so a long thinking turn no longer
  fails a completed review as `provider_events_oversized`. The live
  stream a human watches is unchanged.
- Sparse worker validation worktrees seed the four committed VS Code
  raster fixtures that extension-static tests require. That manager/test
  support is not a VSIX UI feature. The unreadable OpenCode config check
  remains repository-only test work.

## [0.11.49] - 2026-09-19

### Added

- The accepted-task evaluation corpus is resealed against 49 current-byte,
  receipt-authenticated examples, with a live provenance check.
- Outcome-linked NeedFix and SDLC metrics, provider reasoning policy, typed
  learning dispositions and review-chain recovery are included from this wave.

### Fixed

- SDLC metrics use the shared read-only SQLite connector, so repository paths
  containing `#` are encoded correctly rather than opening the wrong database.
- OpenCode's global AIWorkHub MCP registration uses the short `awh` alias and
  remains repository-neutral; reviewer tools and worker adapter identity are
  wired for OpenCode routes.
- Windows and OpenCode fixes documented in the staged 0.11.45-0.11.48 sections
  below are included in this release. Those numbers were written as development
  notes but were never published as Git tags or separate VSIX releases.

## [0.11.48] - 2026-09-16

### Fixed

- OpenCode's Settings model list still dropped newly-discovered models (the
  `nemotron`, `ling`, `mimo` and `muse-spark` variants among them) even after
  0.11.47 fixed the discovery cache handoff: the compact catalog row budget
  (64) was shared unfairly across providers, because every model a repository
  owner had ever individually toggled in `.aiworkhub/config/models.json` was
  treated as a reserved, priority row before any per-provider fair share ran.
  Copilot's long history of individually-toggled `vscode_lm` models consumed
  nearly the whole budget, starving OpenCode's largely-undeclared catalog down
  to a fraction of its real size. `MAX_MODEL_POLICY_CATALOG_ROWS` is raised
  from 64 to 128, comfortably inside the existing 256 ceiling, so today's
  catalog fits without truncation.

## [0.11.47] - 2026-09-16

### Fixed

- OpenCode's model settings still under-reported what was actually installed,
  even after 0.11.46 fixed executable resolution: `remember_preflight_snapshot`
  -- the write side of the cache Settings reuses so it never spawns a second
  `opencode models` probe -- was only ever called from the Workforce catalog
  builder, which the Settings read path does not itself invoke. A Settings
  read taken before the Workforce view had run once therefore always saw an
  empty cache and reported zero OpenCode models, regardless of how many were
  actually installed. `build_preflight` now warms that cache itself, so any
  preflight read -- Settings, Workforce, or the `environment_preflight` tool
  -- keeps it current regardless of call order.

## [0.11.46] - 2026-09-16

### Fixed

- Windows: a fresh, correctly-created terminal-authority key could still be
  refused by the read-side trust check landed in 0.11.44, because the create
  path never hardened the key's DACL and it kept inheriting whatever the
  parent runtime directory already granted. Measured live on this host: the
  create path reproduced the identical refusal after deleting and recreating
  the key, blocking every worker launch. The create path now applies a
  protected, owner-only DACL (granting the token USER and token OWNER SIDs,
  so an elevation change never locks the same account out) before the key is
  ever readable, and a refusal for an existing key now names the specific
  reason instead of an unexplained dead end.
- Windows: OpenCode never appeared as a model-settings route, even when
  correctly installed, because executable resolution refused it outright on
  every Windows host before ever attempting `shutil.which` -- including when
  an administrator supplied an explicit executable override. OpenCode now
  resolves through the exact same path already trusted for `codex_cli` and
  the other Windows-supported adapters.

## [0.11.45] - 2026-09-16

### Fixed

- Windows: Claude Code could never hold the repository's manager seat. The
  verification read only the MCP server's direct parent process, but a Windows
  venv's `Scripts\python.exe` is a redirector that re-executes the base
  interpreter as a separate process, so the server's real parent was always
  that stub rather than `claude.exe`. Measured on this host: server pid 2652
  &lt;- venv-stub pid 38272 &lt;- pid 29612 (`claude.exe`, whose session descriptor
  validated cleanly). The check now walks the full ancestry through one native
  Toolhelp snapshot, skipping only this interpreter's own re-exec hop under the
  same user, and still requires one exact `claude` ancestor with a valid,
  repository-bound session descriptor.
- Windows: native-CLI sandboxing (AppContainer confinement for `claude_cli`,
  `codex_cli` and the other native adapters) reported
  `windows_appcontainer_sandbox_unavailable` on every capable Windows 11 host.
  `DeriveCapabilitySidsFromName` is a security-base export that `kernel32.dll`
  does not forward, and the probe was looking it up there; it is now resolved
  from `kernelbase.dll` (falling back through the documented API sets), where
  Windows actually publishes it.

## [0.11.44] - 2026-09-15

### Fixed

- Windows: a child process that inherited the MCP server's JSON-RPC stdin pipe
  hung before executing its own first instruction, so every `git` the
  coordinator ran burned its whole timeout. `git ls-files -z` inside
  `repository_tracked_paths` spent its full 120 s budget and
  `aiworkhub_task_create` looked like it had stalled, while the create path
  itself answers in 0.16 s. The server now detaches descriptor 0 to the null
  device at startup and keeps a private, non-inheritable reader for the
  protocol stream: task creation went from 120.08 s to 0.09 s. This also closes
  a platform-independent hazard, since a child holding the request pipe could
  consume JSON-RPC bytes addressed to the server.
- Windows: the toolchain authority recorded an empty version fact for every
  installed tool, because no secure sandbox lane exists there to probe through.
  A card declaring `node>=20.0.0` and `ruff>=0.12` was refused as
  `task_contract_unwinnable` on a host carrying Node v22.16.0 and Ruff 0.16.1.
  Version facts are now measured with a shell-free, path-bound, time-limited
  probe, and `python -m <validator>` reports the validator's version instead of
  the interpreter's.
- Windows: the terminal-authority HMAC key followed a symlink and skipped the
  owner check entirely, because `O_NOFOLLOW` does not exist there. The key is
  now refused when it is a reparse point, its identity is re-verified on the
  open descriptor, and its owner and DACL are read from the security
  descriptor, refusing any Everyone/Users/Authenticated Users grant.
- Windows: the reconciler discarded the heartbeat it had just written, because
  the POSIX `mode & 0o077` privacy test is always true against the synthetic
  `0o666` Windows reports. `durable_status_present` now reads true.
- Windows: every reviewer terminal-intent read failed, so no reservation could
  be terminalized and reviewer cards stayed in `processing` with nothing left
  to finish the transition.
- Windows: `python -m <validator>` was not recognised as a validator invocation
  at all, because the interpreter path was split on `/` only and the name
  pattern did not accept `python.exe`.
- Multi-repo binding on Windows: Node reports `lstat().dev` as 0 while
  `fstat().dev` carries the real volume serial, so every valid manifest was
  read as `manifest-unreadable` and no repository could bind.

## [0.11.43] - 2026-09-15

### Added

- The manager MCP surface now exposes `aiworkhub_manager_semantic_edit_prepare`
  and `aiworkhub_manager_semantic_edit_apply`, the same hash-bound range-edit
  tools workers use, and `aiworkhub_manager_bootstrap` reports whether semantic
  edit is available and whether the write gate is open -- so the manager can
  make small, verified range edits instead of a whole-file rewrite.
- A new read-only `aiworkhub_dashboard_skills` surface reports measured skill-
  selection coverage: totals by lifecycle, how many recent receipts selected
  and injected, and the consecutive run of newest receipts that injected
  nothing. An absent or unreadable skill store reports `measured: False` with a
  reason instead of a zero that reads as "healthy and empty."
- A new deterministic, read-only attempt-trajectory export composes a card's
  audit history, process lifecycle ledger, attempt artifacts and recorded
  usage into one canonical JSON document per `request_id`. Every field is
  either measured evidence or an explicit `UNKNOWN`; the accepted-outcome
  signal is only ever granted by the existing sealed acceptance authority,
  never self-declared.
- A fixed, checked-in four-profile external-repository qualification corpus
  (`llvm/llvm-project`, `microsoft/vscode`, `apache/airflow`, `grpc/grpc`,
  each pinned at a release tag's exact commit) and its manifest/run-artifact
  contracts are added as foundation only. Nothing in this change clones,
  builds or executes an external repository, and no performance, cost or
  token claim is established by it -- that stays `UNKNOWN` until a later
  execution phase produces receipt-backed artifacts.

### Fixed

- Source Graph's `calls` mode now resolves a query to the one entity that
  actually *defines* the named symbol before returning call edges, instead of
  matching every entity sharing that name, including imports, decorators and
  annotations. An imported function no longer reads as an ambiguous query, and
  an edge whose callee is recorded by name only is attributed to a definition
  solely when that name is unique across the repository.
- The Windows sandbox/AppContainer route report now names the exact measured
  cause native CLI execution was refused -- host AppContainer APIs
  unavailable, the execution path not wired to them, or the platform is not
  Windows -- from a closed, membership-checked vocabulary, instead of
  publishing one stable blocker code that discarded which of the three
  applied. This changes only the reported reason a route selection failed; it
  does not change, and does not claim, which Windows routes are launchable.
- Oversized Source Graph analytic-mode results returned by the worker AI-tools
  MCP Source Graph route are now spilled in full to a repository-scoped,
  content-addressed store (`.aiworkhub/spill/`) before the bounded preview a
  model sees is built. The truncated wrapper carries a `spill_locator` and
  retrieval hint so the original text stays retrievable and digest-verified
  instead of being discarded the moment it is trimmed. The store has no
  eviction, TTL or size cap yet; that remains out of scope.
- `failure_disposition` now also returns a typed cause/action/retry-scope
  projection derived from the same resolved evidence as its existing legacy
  `failure_class`/`evidence` fields, so the two can never disagree. When a
  bounded log tail names no cause, the classifier now also reads the reason
  or terminal state this repository itself recorded, instead of falling back
  to a blind relaunch.
- The outer validation authority document and the nested Landlock authority
  locator now receive their final file mode (owner-private, and read-only
  0o444 respectively) at creation time, via `O_CREAT|O_EXCL` with a pinned
  umask, instead of a separate chmod-after-write step that silently no-opped
  on `PermissionError`. This closes a window in which the nested locator's
  hardlinked, shared inode could be rewritten in place by the sandboxed
  validator whose own nesting authority that locator establishes.
- A duplicate manager launch request for a task already attached to a live
  worker now returns an idempotent `already_attached` observation of the
  existing claim instead of recording a new blocked-launch episode, which
  previously could overwrite the original worker's processing ownership and
  make its later successful finalization fail closed.
- Three AppContainer-identity launch-denial reasons (platform mismatch,
  invalid identity, repository identity unavailable) are now classified as
  transient and retryable rather than deterministic card defects, closing a
  release-consistency drift between two separate reads of the launch
  platform within the same call.
- The Plan-DAG summary MCP projection now bounds every sampled ID array and
  per-card collision map to 50 entries, with exact `total_count` and
  `truncated` metadata carried alongside each sample, instead of returning
  some of those fields unbounded; the collision-map sample is ordered
  colliding-cards-first so a late colliding card can never be hidden behind
  older collision-free rows.
- The VS Code Webview compact-counter formatter keeps its single-argument
  extraction seam self-contained by moving the locale-aware implementation
  below the pinned declaration line a test harness extracts verbatim. The
  four-significant-digit rendering behavior shipped in 0.11.42 is unchanged.

### Validation

- Sandbox nested-listener test coverage was tightened to stop asserting an
  impossible nested-stacking state, and the NF841 CI fixture no longer
  depends on the ambient umask.
- The release-metadata projection check is clean for tag v0.11.43, and the
  VSIX version gate and scratch-containment gate pass. Release assurance,
  the release evidence pack and VSIX packaging are verified from the
  canonical tree. This change does not push, tag, publish or install
  anything.

## [0.11.42] - 2026-09-15

### Fixed

- The Models view no longer loses whole providers, or routes the repository
  owner explicitly configured, when a bounded catalog read comes back short.
  Ingestion is bounded separately from the compact render bound, the rows that
  survive are chosen per provider only after every provider has been seen, and
  routes named in `.aiworkhub/config/models.json` are reserved under both the
  identity they were written with and the canonical policy identity the catalog
  row carries -- so a vendor-keyed OpenCode decision pins the row it was written
  for. Both bounds stop at a hard ceiling, and pins that do not fit past it are
  counted as refused rather than dropped in silence.
- Counts that a bounded source truncated upstream are no longer published as
  exact totals. The OpenCode producer's row cap and the editor bridge's model
  slice are read as evidence that an upstream bound already truncated the list,
  never to re-impose one, and the payload carries per-provider
  total/returned/truncated counts beside each source's ingestion loss. The
  Webview labels a row by the bound that produced it -- `declared, not
  discovered`, `configured, origin unknown past the host bound`, `configured,
  past the source bound` -- and names the host that cut the tail instead of
  attributing the editor's cap to OpenCode rows.
- Compact counters in the web dashboard and in the VS Code Webview keep four
  significant digits, so every integer in a decade stays distinct: 1000 renders
  as `1k` and 1001 as `1.001k` instead of collapsing to the same label. A
  mantissa that rounding carries to 1000 promotes its tier, so 999999999 reads
  as `1B` rather than a grouped `1,000M`, and the decimal separator follows the
  reader's locale through `navigator.language`.

### Changed

- The repository-local `.kilo/` directory is ignored, keeping local Kilo state
  out of the canonical tree.

### Validation

- The bounded Models payload and its Webview projection are covered by the
  dashboard MCP app and KPI dashboard regression suites added with the fix; the
  compact counters are covered by the dashboard and Webview counter-precision
  suites, which pin one deterministic locale rather than asserting against the
  host's.
- The release-metadata projection check is clean for tag v0.11.42, and the VSIX
  version gate and scratch-containment gate pass. Release assurance, the release
  evidence pack and VSIX packaging are verified from the canonical tree. This
  change does not push, tag, publish or install anything.

## [0.11.41] - 2026-09-14

### Fixed

- Windows native-CLI workers now actually launch inside the repo-scoped
  AppContainer profile and its kill-on-close Job Object. The launcher writes the
  execution backend together with the canonical `repo_id` and the normalized
  `worker_kind`, and refuses the launch before spawn when that identity cannot
  be established; the supervisor dispatches on that exact backend token and
  refuses any other spelling instead of falling through to a plain subprocess.
- The Windows confinement report now derives the boundary in force from the
  three facts it measures -- platform, host AppContainer APIs and launch-path
  wiring -- rather than returning a constant, so a host that does not qualify is
  still described as bounded by worker process-tree lifetime only.
- A Windows extension host resuming from idle no longer loses repository
  discovery to a single transient fault. The manifest read now takes at most one
  immediate retry, authorized only for a transient cause (Win32
  `ERROR_INVALID_HANDLE`, `ERROR_SHARING_VIOLATION`, `ERROR_LOCK_VIOLATION`, or
  POSIX `EINTR`), and that retry is a whole new attempt on a brand-new
  descriptor which repeats the symlink, regular-file and dev/ino identity
  checks. A missing manifest, invalid UTF-8/JSON, a non-object payload, a
  foreign repository and every identity or security rejection stay fail-closed
  on the first attempt; there is no sleep, no backoff and no second retry.
- Shared-router repository discovery now reads identity through that one
  validated `repository_state` manifest reader instead of a second local JSON
  parser, inheriting the same checks and the same single bounded recovery while
  still degrading to an empty id rather than raising.

### Validation

- The Windows AppContainer wiring is proved by deterministic fake-Windows
  behaviour tests that drive the real launcher and supervisor call path on
  Linux. Those seams cannot prove a Win32 syscall: NF-2026-00452 stays open
  until a real Windows read-only canary runs after this release, and this
  release claims no live-Windows execution evidence.
- The bounded manifest recovery is covered by repository-state and shared-router
  regressions asserting that exactly one retry is authorized, that the retry
  re-runs every identity check on a fresh descriptor, and that non-transient
  causes are never retried into acceptance.

## [0.11.40] - 2026-09-14

### Fixed

- Rejecting a validation-only replay now invalidates that episode's replay
  grant, so the next rework claim invokes a provider instead of rerunning the
  rejected candidate bytes indefinitely.
- Rejecting one parent now cancels only its bound reviewer children; foreign
  review tasks are skipped without being reported as finalized or terminated.

### Validation

- Rework/rejection lifecycle coverage passes with 121 tests, including a
  regression proving a rejected replay grant cannot survive into the successor
  claim. The reviewer-cleanup regression suite passes with 99 focused tests.

## [0.11.39] - 2026-09-14

### Fixed

- Review lifecycle reservation now advances its persistent pending cursor only
  through the action actually selected. Returning a deferred head to pending no
  longer wraps the cursor immediately and starves later ready review chains.
- An exhausted pending round performs at most one bounded rollover scan, so
  blocked descendants do not regress the existing one-call progress guarantee.

### Validation

- The review lifecycle, orchestrator, replay, task-store, single-writer and
  reconciler suites pass with 274 tests. A regression test proves a deferred
  first chain cannot prevent a later ready chain from being reserved.

## [0.11.38] - 2026-09-14

### Fixed

- Automatic quality-review recovery now drains a bounded batch of reservable
  lifecycle actions on every reconciler pass. A deferred first action can no
  longer hold the remaining review queue behind one multi-minute scan.
- Task MCP writes share one serialized writer boundary and reusable lock
  descriptor, reducing SQLite writer contention and lock churn.
- Validation-only replay preserves workspace/toolchain authority, while
  disposed reviewer processes and callback schema initialization are handled
  deterministically instead of creating repeated mechanical failures.
- Foreign reviewer children no longer generate disposition-event floods, and
  replayable review progress is compacted before it reaches model context.

### Validation

- The reconciler, liveness and review-orchestrator suite passes with 191 tests.
  A production-shaped 35-action backlog proves a newly seeded target is reached
  in six bounded passes without duplicate execution.

## [0.11.36] - 2026-09-13

### Fixed

- Validation now checks executable authority receipts with the same bounded
  fingerprint primitive that creates them. Real binaries larger than 1 MiB no
  longer fail provider-free replay before the first declared validation command.

### Validation

- A production-shaped executable larger than 1 MiB proves receipt creation and
  validation share one identity contract. The authority, validation and replay
  suite passes with 565 tests and 2 skips.

## [0.11.35] - 2026-09-13

### Fixed

- Toolchain authority now verifies executable identities before reusing a
  snapshot loaded from the durable cache. A stale or cross-namespace snapshot
  is re-derived instead of being signed into a validation request that must
  immediately fail with `validation_toolchain_authority_executable_identity_drift`.

### Validation

- Regression coverage replaces a persisted executable and proves that a new
  authority instance rejects the stale disk snapshot and measures the current
  toolchain. The full Python suite passes before packaging.

## [0.11.34] - 2026-09-13

### Fixed

- Provider-free validation replay now carries the full `read_first` contract
  into its isolated request, preserving the HMAC-bound toolchain cache
  identity before declared validations run.

### Validation

- Regression coverage uses a non-empty `read_first` contract and verifies the
  replay request against the original toolchain authority receipt.

## [0.11.33] - 2026-09-13

### Fixed

- Repeated provider-free validation replay now preserves authenticated worker
  MCP evidence across a mechanically failed replay instead of stopping with
  `validation_only_replay_predecessor_worker_mcp_gate_missing`.

### Security

- Inherited replay evidence is accepted only when the coordinator-owned
  request packet matches the exact task, request, repository, claim epoch,
  predecessor and retained path hashes; mismatches continue to fail closed.

### Validation

- Regression coverage proves both successful two-hop inheritance and rejection
  of altered provider-launch, request-identity and claim-epoch fields.

## [0.11.32] - 2026-09-13

### Fixed

- Authenticated validation-only replay now accepts an exact retained candidate
  whose bytes differ from the current canonical parent, while continuing to
  bind the replay to task, actor, predecessor request, claim epoch, path and
  SHA-256.

### Validation

- Regression coverage exercises a retained predecessor delta against a newer
  parent and proves that the same unchanged delta still fails closed without
  the one-episode replay authorization.

## [0.11.31] - 2026-09-13

### Fixed

- Provider-free validation-only replay now preserves the complete signed task
  card identity in finalization metadata, so retained candidates can rerun
  their declared gates without weakening cross-request receipt protection.

### Validation

- Regression coverage verifies the replay metadata against the canonical
  HMAC-bound toolchain receipt; the affected launcher, blocked-rework and
  executable-resolution suites pass before packaging.

## [0.11.30] - 2026-09-13

### Fixed

- Reconciliation now materializes missing automatic-review children for sealed
  review-ready candidates and recovers zero-child review chains without manual
  reviewer launches.
- Mechanical review parks, blocked-review learning identities, retained-delta
  reroutes, and pending launch failures now preserve their authoritative
  lifecycle and failure classification across retries.
- Read-only analysis and research complete without code-validation or reviewer
  requirements that cannot add assurance to a mutation-free result.
- OpenCode workers receive isolated authentication, support classic Snap under
  Landlock, and seal capacity refusals as provider evidence instead of leaving
  ambiguous failed attempts.
- VS Code LM finalization preserves valid partial finals while continuing to
  reject contradictory or unauthenticated terminal evidence.

### Validation

- The release activates the already-reviewed zero-child recovery and related
  mechanical-failure regressions now present in the canonical tree. Python,
  extension, release-metadata, package and fresh-install smoke gates are run
  before tagging.

## [0.11.29] - 2026-09-13

### Added

- Repository Settings now projects discovered OpenCode identities into a
  bounded, collapsible provider-to-model tree. Exact model children remain
  distinct from installation, policy enablement, launchability, access, and
  observed round-trip evidence.

### Fixed

- Settings reuses the workforce catalog's cached environment-preflight
  snapshot instead of spawning a second `opencode models` probe during the
  same refresh.
- Automatic VS Code LM quality reviewers now receive one unambiguous terminal
  contract: submit the authenticated report exactly once through the
  request-bound review tool, eliminating the prior printed-JSON/tool-call
  contradiction.
- The reconciler now reconstructs missing automatic-review chains for sealed
  `review_ready` candidates, while permanently stale manager-ready projections
  are quarantined instead of starving newer review work.
- Worker timeout is a monotonic hard wall on every execution backend; output,
  heartbeat, progress and usage events cannot extend it.
- Validation retains trusted pytest runtime roots and explicit sandboxed
  project imports, accepts only verified no-op metadata requests on hardlinks,
  and recognizes candidate bytes that are already canonical.
- Required-output validation counts an inherited rework file only when its
  request identity and digest match an authenticated sealed predecessor.

### Validation

- OpenCode model projection and tree rendering are covered by focused Python
  dashboard/catalog tests and Node Webview tests. The complete release passed
  10,357 Python tests and the full 50-file extension suite, plus Ruff, release
  metadata and diff checks.

## [0.11.28] - 2026-09-12

### Fixed

- Manager acceptance now retains authenticated automatic-review receipts after
  their reviewer cards are archived, so a completed correctness/security chain
  remains visible to the server-bound reviewer census and does not trigger
  duplicate reviewer work.

### Validation

- Regression coverage exercises archived reviewer enumeration through the
  production accept-preview path, alongside the existing authenticated receipt
  verification suite.

## [0.11.27] - 2026-09-12

### Fixed

- Automatic quality review can retry an alternate eligible reviewer route
  after a mechanical route failure, while preserving the manager as the sole
  authority for accepting or returning the implementation target.
- Review reconciliation recovers authenticated chains that an older runtime
  terminalized only because no reviewer route was available, without treating
  transient route availability as a verdict on candidate code.
- OpenCode JSON/SSE terminal and usage events now distinguish top-level
  completion from child-session activity and deduplicate cumulative token,
  cache, and cost evidence.

### Added

- A fail-closed OpenCode CLI runtime foundation: exact `provider/model`
  identities, Linux executable resolution, native JSON command construction,
  and a request-local permission contract that denies built-in tools by
  default and allows only the bounded AIWorkHub worker MCP surface.

### Limitations

- OpenCode is staged but is not yet workforce-eligible or selectable in the
  dashboard. Model discovery, task-route wiring, UI settings, and a live
  end-to-end canary remain required before production use.
- Cross-process SQLite single-writer ownership remains open; this release does
  not claim that all `database is locked` paths are eliminated.

### Validation

- Release qualification covers the full Python and VS Code extension suites,
  Ruff, metadata consistency, VSIX packaging, and packaged-runtime smoke tests.

## [0.11.26] - 2026-09-11

### Fixed

- `record_launch_blocker` tolerates an unready/absent storage manifest instead
  of letting `StorageNotReadyError` mask the real launch-rejection reason,
  restoring 6 tests broken by the prior release's storage fail-closed change.
- Workforce catalog rows carry explicit `manager`, `implementation_worker`,
  and `reviewer` booleans with tested safe defaults for legacy rows; `codex`
  and `codex_gpt*` routes are always forced manager-only regardless of
  declared values.
- The AppContainer-supervisor-identity launch seam and its `sys.platform`
  dependency are now declared in both the launch-isolation seam registry and
  the OS-dependency boundary baseline, closing a gap left by the prior
  release.

### Added

- Research: a provenance-pinned Ponytail adoption contract extending the
  universal-development-skills artifact (upstream `DietrichGebert/ponytail`,
  MIT), ranking the minimal-solution ladder and related concepts against the
  existing skill registry, recipes, and semantic-edit evidence.

### Known issues

- Four pre-existing regressions remain open and are not fixed in this
  release: automatic quality-review launch failing to complete the
  correctness/security chain for two related cards, a toolchain-cache
  finalization receipt check, MCP stdio server write-gate visibility with no
  `ALLOW_WRITES` set, and `server.main()`'s Source Graph bootstrap ordering.
  Tracked as NF-2026-00796 (clusters C/D/G) and NF-2026-00798 (recovery
  lineage fail-closed gap).

### Validation

- Full suite: 10,188 passed, 7 failed (the four pre-existing issues above),
  45 skipped.

## [0.11.25] - 2026-09-10

### Fixed

- Candidate and quality-review finalization no longer wake the manager before
  the system-owned correctness, security, and code-quality chain completes.
- The completed chain seals an authenticated manager-ready aggregate bound to
  the exact candidate, claim, packet, reviewer requests, reports, receipts,
  and submissions, then atomically emits exactly one manager callback.
- Manager-owned acceptance, rejection, archival, and linked-NeedFix closure
  remain outside review automation without head-of-line blocking later chains.
- Persisted template provenance is bound before required-output validation, so
  launch-time expansion cannot be mistaken for an unclassified task contract.
- Historical `target_accept` receipts remain readable but cannot repopulate the
  new manager queue or block review-orchestrator startup.

### Validation

- The complete Python suite passes: 10,200 passed and 44 skipped.

## [0.11.24] - 2026-09-10

### Fixed

- Windows Source Graph refresh now clears a retained build identity only when
  the non-signalling PID probe definitively proves that process absent; a live,
  recycled, malformed, or unprovable identity remains fenced.
- Daemon shutdown rewrites a retained identity only for its exact locally owned
  process handle, so reload cannot turn a foreign owner into a permanent
  `build_start_fenced` state.
- Source Graph health reports stopped writers as stopped, and code preflight no
  longer treats an old readable generation as ready when refresh is stopped,
  degraded, stale, fenced, or its latest refresh job failed.

### Validation

- Windows lifecycle simulations and the focused Source Graph/preflight suite
  pass on Linux. Owner-machine Windows live refresh qualification remains open.

## [0.11.23] - 2026-09-10

### Fixed

- Automatic quality-review orchestration no longer waits on a Source Graph
  partition receipt that can only be created by the reviewer launch itself;
  launch-owned prewarm still fails closed before provider execution.
- Dashboard foundation telemetry stays compact and opens its full Skills,
  Tool Recipes, and Semantic Edit evidence in an accessible popup.

### Added

- A source-audited design for universal, provider-neutral development skills
  and their future A/B evaluation is documented.

### Limitations

- Manager-ready notification still needs to be delayed until the automatic
  reviewer chain has completed (NF769).
- Source Graph durable single-owner (NF761) and the secure native
  SemLock-capable validation lane (NF690) remain open.

## [0.11.22] - 2026-09-10

### Fixed

- Dashboard full-snapshot hydration now includes Skills, Tool Recipes, and
  Semantic Edit.
- Canonical `task_queue.sqlite` mutation paths now take a single
  cross-process writer lease while concurrent readonly access remains
  available.
- SemLock preflight denial now emits exact per-command validation receipt
  cardinality.

### Limitations

- Source Graph durable single-owner (NF761) remains open.
- The secure native SemLock-capable validation lane (NF690) remains open.

## [0.11.21] - 2026-09-10

### Fixed

- Authenticated parse-broken repair launch now accepts request-scoped
  overlay evidence at prefetch, hides stale canonical symbols, and fails
  closed on identity, hash, or scope mismatch.
- Dashboard Tool Recipes, Skills, and Semantic Edit telemetry classify
  unavailable evidence separately from a measured zero (NF722).
- Compatibility repair (NF757).
- Release CI provenance requires a completed successful push run for the
  exact tag commit.

## [0.11.20] - 2026-09-10

### Fixed

- Source Graph `deadmethods` now reports exact entrypoint truth (NF568).
- Nested quality-review findings now normalize to the canonical finding
  schema (NF747).
- Quality review now delivers a single reviewer packet (NF748).

## [0.11.19] - 2026-09-09

### Fixed

- Worker, review and rework stages now preserve the authenticated request
  identity so later stages stay on the same request.
- Authenticated parse-broken rework prefetch (NF736) loads the retained
  candidate instead of asking the worker to rediscover it.
- Bounded missing-create finalization (NF737) stops after one exact
  correction when the same required create is still missing.
- VSIX packaging validation stays scratch-contained (NF745) and does not
  write outside the bounded workspace.
- The Marketplace landing page is restored as a complete page with the
  repository screenshot and architecture assets.
- Root generated `data/` JSONL hygiene (NF573) classifies root `data/` as
  artifacts and skips root `data/*.jsonl` in untargeted bodygrep before
  content/result-budget consumption, while targeted queries and nested
  package data remain available.

## [0.11.18] - 2026-09-09

### Fixed

- Quality-review launch now reconciles the canonical
  `review/review/review_ready` card state across both admission and background
  packet preparation. Later state-less orchestration events no longer reject a
  valid target before provider start, while a target that has left review still
  fails closed.

## [0.11.17] - 2026-09-09

### Fixed

- Editor-hosted finalization now stops after the same missing required-create
  rejection repeats, returning the typed `vscode_lm_finalization_nonprogress`
  failure instead of spending additional provider turns. A changed rejected
  path still receives its own exact `v3_create` correction and may complete.

## [0.11.16] - 2026-09-09

### Fixed

- Module-form validation now accepts the exact interpreter already running
  AIWorkHub when a hosted toolcache exposes that same endpoint as
  world-writable. Arbitrary world-writable executables remain refused, and
  failed validation rows now retain the resolver reason for CI diagnosis.

## [0.11.15] - 2026-09-09

### Fixed

- Code-worker launches that reach their timeout-derived zero-required-output
  deadline now cancel through the canonical lifecycle with a distinct reason,
  instead of emitting a warning and burning the rest of a long provider run.
  Read-only cards, explicit unchanged-output contracts and real write deltas
  remain exempt.

## [0.11.14] - 2026-09-09

### Fixed

- Retained rework now distinguishes worker-editable residual artifacts from
  out-of-scope system prerequisites. Prerequisites remain in the sealed audit
  packet, while an actual out-of-scope predecessor change still fails closed.

## [0.11.13] - 2026-09-09

### Fixed

- Editor-hosted quality reviewers can submit durable verdicts through the
  bridge, and route capability truth now follows the dispatch surface instead
  of leaving `reviewer_submit` unknown.
- Validation preflights Python multiprocessing semaphore support inside the
  actual sandbox and reports a stable unsupported capability when the host
  denies it, instead of repeatedly failing valid candidates with `PermissionError`.
- Kilo/Grok `step-finish` usage now records nested token/cache counters and
  provider-reported cost. Token counters retain snapshot/max semantics while
  each distinct direct `part.cost` event is accumulated exactly once.
- Worker-policy tests preserve Claude's one-shot deferred-schema instruction
  without adding those prompt bytes to Codex, Grok or other transports.

## [0.11.12] - 2026-09-09

### Fixed

- Workforce telemetry now separates route startability, access probes,
  historical evidence, current round-trip observation and provider outcome;
  installation alone can no longer read as a successful live execution.
- A real terminal provider failure now proves that a route was observed without
  falsely reporting the route as available or successful.
- VS Code LM workers keep semantic staging open until every immutable required
  output is staged, name the exact next path/action, and terminate repeated
  refusal with a bounded stage-specific error instead of a broad turn limit.
- Complete staged edit/create envelopes finalize offline without an extra
  provider turn on both text and native tool-calling routes.

## [0.11.11] - 2026-09-09

### Fixed

- Generated Codex worker configuration now declares the exact enabled MCP tool
  set instead of allowing the host to expose only `exit_preflight`.
- Code-worker launch fails closed unless Source Graph and both semantic-edit
  operations are enabled; reviewer-bound Codex runs retain their review tools.
- Claude's deferred-schema `ToolSearch` instruction is now rendered only for
  the Claude CLI and is never sent to Codex or other transports.

## [0.11.10] - 2026-09-09

### Fixed

- Pending retries can be rerouted through a workforce-catalog route even when the
  task carries a retained rework delta; the sealed candidate remains preserved.
- Worker-side validation now resolves bare `python` and `python -m` commands to
  the same trusted canonical interpreter as finalization, including isolated
  `-P -m` module execution.

## [0.11.9] - 2026-09-09

### Added

- The instruction the models actually receive now names the AIWorkHub tool for
  every surface it forbids. The policy forbade raw search and a whole-file
  rewrite in prose and never said what to use instead, so a model with no named
  substitute reached for the next available thing. The worker runtime policy
  carries a derived substitution table -- raw search to Source Graph, a whole
  file rewrite to semantic edit prepare/apply, a retyped validation command to
  the bounded validation runner, an unbounded read to one Source Graph preview,
  and calling your own work finished to the exit rehearsal. Both sides are
  derived from the tuples that define them, so a renamed tool cannot leave a
  dangling instruction behind.
- A worker can declare a semantic-edit exception and have it recorded.
  `aiworkhub_worker_semantic_edit_exception_declare` writes the exception, the
  path and the reason into the HMAC-authenticated audit ledger, and the
  coverage record moves that path out of `undeclared_raw_only`. The policy
  always had three legitimate exceptions -- a new file, a change spanning most
  of a file, an adapter without the tools -- and until now taking one was
  indistinguishable from ignoring the rule.
- Semantic edit coverage is measured per attempt and attached to the terminal
  event: which changed paths were reached by an apply, which were raw only,
  which exceptions were declared or derived, and five named reasons a run could
  not be measured rather than a false zero. It is measurement, not a gate; a
  test asserts no acceptance module reads it.
- The manager seat has the same semantic-edit pair over MCP, with its own
  audit ledger, so a manager correction is recorded the way a worker's is.
- A relaunch that cannot produce a different outcome is refused, and the
  refusal names the two legal moves: reroute the launch identity, or authorize
  the repeat with a reason.
- A reviewer receives the findings from earlier rounds on the same task, with
  line numbers carried only where the cited file is byte-identical and withheld
  where it is not; a stale line number is worse than none.

### Fixed

- Six of the nine supported adapters were told their tools were
  "provider-blocked" when nothing blocked them. Three of those six were told it
  while their tool surface refuses more completely than any flag: AIWorkHub is
  the tool server for the in-process bridge, and the twenty tools it offers are
  every one `aiworkhub_*`, with no raw search and no raw editor among them. The
  notice now renders only for the three transports that genuinely have no
  launch-time lever, and enforcement is read from both mechanisms rather than
  from the argv flag alone.
- The validation line claimed pytest, ruff and mypy were provider-blocked. On
  six adapters nothing blocked them, and on the three that do, prefix matching
  means `Bash(pytest *)` never matches `<python> -m pytest`, the spelling this
  repository actually uses. It now states the reason that is true everywhere: a
  hand-typed run is unreceipted, so it does not count.
- A build worker is denied the raw editor at launch. `Edit` sat on the granted
  tool list beside semantic edit prepare/apply and was denied nowhere, which is
  why 1,500 of 2,648 verified attempts that changed a file made zero semantic
  applies. Measured before the change: of 547 `Edit` calls, 523 hit a file the
  run never prepared at all -- the semantic path was not weighed and rejected,
  it was never entered. `Write` is kept, because 82% of its use authors a new
  file and no tool substitutes for that. The deny is launch-only and never
  reaches the repository's tracked `.claude/settings.json`.
- Eleven MCP contract and smoke gates had never run: pytest collects `test_*.py`
  and they are named `mcp_*.py`. Eight now run under a driver that also fails if
  a new gate file is neither driven nor declared unrun with a reason. The
  contract drift they had accumulated was not an SDK change but this project's
  own `geoai_task_*` to `aiworkhub_task_*` rename, which FastMCP writes into
  every schema title; substituting the old prefix reproduces the old fingerprint
  byte-exactly.
- An accept or a reject now writes the decision, the changed paths with their
  hashes and the review-feedback digest into the session store, so a rework
  worker's injected context carries its predecessor's decision instead of
  nothing.
- A citation that named a line range in a twelve-thousand-line file moved three
  times in one day on unrelated edits. It names the function now, and the test
  refuses a line-range citation outright.
## [0.11.8] - 2026-09-08

### Fixed

- The validation sandbox's seccomp filter could not be installed on any
  position-independent interpreter, which is every distribution build and every
  `actions/setup-python` runtime. `seccomp_rule_add` was bound without
  `argtypes`, so the filter context -- a pointer that `seccomp_init` returns as
  a Python int -- was converted to a C `int` and silently truncated to its low
  32 bits. On a non-PIE interpreter the heap sits below 4 GiB and the
  truncation is invisible, which is why it passed here for months; on a PIE
  interpreter libseccomp dereferenced a wild pointer and the process died of
  SIGSEGV with no output, taking the whole metadata filter with it. The
  boundary never widened: the wrapper crashed rather than allowing anything.
- The two existing end-to-end broker tests skip when the capability probe
  reports "unsupported" -- and this defect is what made that probe report
  unsupported, so they had been silently skipping on every CI run. The
  timestamp broker test now measures which filter the host actually installed
  and asserts that path: brokered means the timestamps are applied, a landlock
  filter without user notification means the syscall is refused with EPERM. It
  no longer skips.

## [0.11.7] - 2026-09-08

### Fixed

- Manager bootstrap started a daemon thread on every call to run task hygiene
  off the request path. Bootstrap is also the route gate for every manager
  tool, so a long-lived manager process was almost never single-threaded --
  and the validation sandbox's metadata broker forks. A fork from a
  multi-threaded process killed the broker's child on SIGSEGV with no output
  on all three CI Python versions, while passing on a 16-core developer
  machine. Hygiene now runs on the caller's thread and only when someone
  offers: the bootstrap tool does, the route gate does not, and the
  reconciler's GC pass owns the repositories nobody bootstraps. The measured
  saving stands, because it was the ~470 gate calls per session and not the 53
  bootstraps that were paying 2.77s each.

## [0.11.6] - 2026-09-08

A token-burn audit measured where the models actually spend context, and this
release moves the mechanical half of that work into AIWorkHub. The measurements
are from 6,587 ledger attempt records (6.06B input tokens), 780 worker runs,
1,141 reviewer runs and 27 manager sessions.

The audit's first finding was that the received wisdom was wrong: strict
ceremony is 0.1% of worker tool-result bytes and the worker prompt is 10 KB,
6% of its cap. The burn is the tool loop -- validation output 43% of bytes,
discovery 39% -- and every relay turn re-reads a context that grows from 36K to
139K tokens. So this release optimizes turns and reply shape, not prompt text.

### Added

- `aiworkhub_manager_recipe_run` executes a registered tool recipe and persists
  a receipt, and `aiworkhub_manager_recipe_usage` reports per recipe: runs,
  distinct actors, last run and exit distribution. The receipt's actor is
  derived from the verified manager route; no tool exposes a parameter that
  could name one.
- `aiworkhub.recipes` ships seven operator recipes as package modules --
  task events, usage rollup, request log tail, attempt validation, worktree
  diff, process liveness, repo test subset -- replacing the ad-hoc Python
  heredocs that were 48% of manager Bash calls.
- `aiworkhub_agent_accept_preview` returns exactly what would block an accept
  before any combined tree is materialized. 49 of 159 measured accept attempts
  failed on a blocker that was knowable in advance, after two validation runs
  had been paid for.
- `aiworkhub_manager_skill_usage` reports per skill: proposals, evidence by
  outcome, distinct actors and the exact reason a skill is not injectable.
- Skill evidence is now produced by the decision itself, one row per skill the
  card received, with the actor derived from the card's runner. Across 3,383
  recorded decisions there were 0 evidence rows, so no skill could ever reach
  the two distinct actors activation requires.

### Changed

- `manager_bootstrap` returns the identity block on every call and the contract
  prose once per verified session: 9,372 B to 1,699 B on the second call. It
  also folds in `repository_current` and `task_health`, so the start sequence is
  one call, and hygiene runs off the request path.
- Mutation tools answer with receipts instead of echoes. `reject_review` was
  17.8 KB of which ~80% was the manager's own reason, unchanged card fields and
  hash baselines; `task_create` echoed 85% of its own input.
- Source Graph fits an oversized focus reply to the cap in one plain-JSON page
  instead of paging it as base64 that no caller decoded, folds the duplicate
  `ranked_symbols`/`hot_symbols` lists into the match rows, and infers
  `workflow_stage` from the ledger.
- `semantic_edit_prepare` returns a hash-only receipt for a range this server
  already delivered. 83% of prepares were never applied, carrying 24.9 MB of
  text the model already held.
- The reviewer packet carries only the lens being reviewed, so it fits inline
  instead of forcing a tool round trip; it now also carries the complete diff
  hunks and the validation output tails the prompt already promised.
- The tool-use policy makes the semantic editor mandatory for changing an
  existing file, with the exceptions named so the rule is followable.
- `launch` derives runner, topic and adapter from the card; `accept_review`
  derives its reviewer ids and risk tier.
- Card creation reports test-scope gaps: 225 of 1,624 writable cards name a
  test in a validation command they cannot write, and 548 leave an existing
  same-stem test outside scope.

### Fixed

- The rework failure delta never reached a rework worker: the crash-retry
  packet was gated on a non-zero exit and every validation_failed predecessor
  exits 0. 999 reworks re-discovered a failure the finalizer had measured, and
  66% failed validation again.
- The automatic review driver was dead. It read the target identity from card
  keys no card carries, so 0 of 627 chains resolved and 504 launch actions
  failed on identity; the manager launched 570 reviewers by hand.
- A reviewer receipt's packet digest was compared against the chain's
  attempt-artifact manifest digest -- two digests of different objects, equal in
  0 of 103 real comparisons, so the branch could only ever raise.
- Usage records dropped `topic`, leaving 1.92B input tokens (31.6%)
  unattributed although the launcher computed it and the card stores it.
- Backfilled usage rows were stamped with the backfill instant, so the day
  buckets and the retry ordering were wrong for a quarter of all records.
- The injected worker orientation was empty in 680 of 680 bundles: the hit
  counter counted the echoed query tokens as hits, so the emptiness check could
  never fire.
- Stale pending callbacks fenced task hygiene until an optional manager call
  happened to prune them; the reconciler's GC pass now owns it.
- Read-only reviewers inherited the build worker's Grep/Glob deny from the
  repository settings, so 25% of their Bash calls were refused and they
  substituted subagents and whole-file reads.
- The operator recipe scripts were never tracked by git, so they were
  unrunnable in CI, in a fresh clone and in every worker worktree.
- A read-only queue connection built its SQLite URI by string interpolation, so
  a repository path containing `#` opened a different file read-write.

### Fixed (release plumbing found while shipping this)

- Release qualification installed pytest without pytest-xdist while the
  project's addopts pin `-n auto --dist loadfile`, so every platform job
  exited in under 25 seconds on `unrecognized arguments: -n --dist` without
  collecting a test. It had been failing that way on the previous tag too, so
  no release had actually qualified.
- The per-project seeding tests asserted the toolchain of the machine that ran
  them. Seeding requires a project to declare a tool AND the host to have it,
  so a test that declared ruff and then asked the machine whether ruff exists
  was testing the machine. The decision is now exercised against stated
  evidence, verified in a virtualenv built to match the CI job and under a
  simulation where nothing resolves at all.

## [0.11.5] - 2026-09-08

### Fixed

- Read-only research and quality-review tasks now bind the required outcome
  receipt when accepted, so successful verification can finish the task.
  Missing or mismatched receipts remain rejected.

## [0.11.4] - 2026-09-08

### Fixed

- Validation commands can update timestamps on their authenticated scratch files
  through the metadata broker, including Python and Node file-descriptor calls.
  File ownership and path restrictions remain enforced.
- Windows job and file metadata structures now share canonical declarations
  across process supervision, file operations and temporary-file handling.
- Successful task rework preserves the authenticated candidate across review
  rejection and verifies retained artifacts before restoring the same attempt.

## [0.11.3] - 2026-09-07

### Fixed

- The correction record is mined into skill candidates. 669 statements over
  585 cards cluster by RULE rather than by file -- the miner strips backticked
  code, quoted literals, paths, identifiers, card ids, digits and the card's
  own write set before any similarity is computed, so what survives is what a
  statement asserts rather than what it is about. A candidate needs three
  distinct cards in three distinct files; 596 single incidents are refused, and
  the real record yields five. The learning ledger's 49 commits come from only
  28 cards -- one card wrote seven differently-worded invariants in an
  afternoon -- so counting statements would have manufactured seven
  confirmations from one incident.
- A skill declared at a lower risk tier now applies upward. It matched exactly,
  so a rule written for medium never reached the high-risk card that needed it
  more. The relation is deliberately asymmetric: a critical-only precaution is
  not owed by low-risk work.
- The path cards are actually created on can declare the skill vocabulary.
  `core.create_task` had carried all five selection dimensions for some time
  and neither MCP surface exposed them, which is why 0 of 4,628 stored cards
  carry them. `skill_task_family` now defaults to the family the card's own
  template declares.
- A transient provider hiccup, an expired credential and a real defect stop
  dying the same way. Nothing is classified from prose: each class rests on a
  typed field, a status the provider returned, or a refusal kind the boundary
  already establishes. Transient returns the card to pending with its workspace
  intact; credential never sweeps the workspace, which is what was discarding
  finished work when a credential expired at the end of a run; defect is the
  only class that earns `blocked` and is never inferred from an exit code.
  Everything else stays unknown and behaves as before.
- A route is extinguished by its outcomes rather than its registration. The
  failure circuit was computed once per catalog row, so a route with no row
  belonged to no circuit and its counter stayed at zero through 105 launches of
  a model the account cannot use. Replayed against the real sequence, those 105
  launches become 1.
- A blocked transition without a reason is closed. 14 of 15 reasonless blocked
  cards were manager rejections that HAD a reason -- it went into the review
  feedback and the event payload while the field an operator reads stayed
  empty.
- An unattended retry asks the disposition instead of re-deriving it, and
  refuses a class nobody reasoned about rather than treating silence as
  permission.
- `_launch_isolated` is extracted: 13,580 lines to 12,572, 1,043 moved with 8
  altered, and all 69 injection seams re-bound from the live module at call
  time. Freezing one of them turns five tests red, which is the silent failure
  the guard exists for.
- The dashboard's coding-foundation cards say loading before they say nothing.
  They asserted "No sample / No evidence" at first paint while the default
  snapshot had simply not sent the field yet.
