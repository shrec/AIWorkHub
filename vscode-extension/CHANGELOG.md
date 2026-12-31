# AIWorkHub for VS Code — Changelog

## 0.13.62 — 2027-01-01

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

## 0.13.61 — 2026-12-29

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

## 0.13.60 — 2026-12-28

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

## 0.13.57 — 2026-12-26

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

## 0.13.56 — 2026-12-26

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

## 0.13.55 — 2026-12-25

The first published release since 0.13.38; the versions in between were local builds.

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

## 0.13.54 — 2026-12-25

### Fixed

- The defect origin of a fixed bug is searched again while the accept commit is still being written; a missing commit is no longer stored as the final answer (NF-2026-03152)

### Changed

- Finished cards store a digest and an entry count instead of their full tree baseline maps, so the task database stops growing by hundreds of megabytes; the maps are read back from the request file (NF-2026-03151)
- The background cleanup of the task database reads the protected cards once per pass instead of once per batch: 25 s instead of 148 s on a 1.29 GB database (NF-2026-03153)

## 0.13.53 — 2026-12-25

### Fixed

- Manager-session cost is wrong: stale model prices, 1h cache writes priced as 5m, two-model sessions unpriced (NF-2026-03147)
- The base comparison judges a red neighbour test on a HEAD newer than the tree it failed in (NF-2026-03150)

### Changed

- Search replies repeat the query and path on every hit, and the size fit silently loses half of the hits (NF-2026-03146)
- The accept and reject tool schemas are 13-14 KB of prose each and are reloaded after every compaction (NF-2026-03148)

## 0.13.52 — 2026-12-25

### Fixed

- On a mature repository the full dashboard snapshot is over its byte bound, so usage, returns, runs, warnings and statistics are all empty (NF-2026-03144)

### Changed

- Modern dashboard view: replace the first layout with the polished one (panel on demand, compact overview, no cut columns or badges) (NF-2026-03142)
- Dashboard texts are hard to read: odd counters, ungrouped money, raw state words, raw JSON entries, accepted runs in warning colour (NF-2026-03143)
- Dashboard refresh reads every task row once per status and recounts unchanged decisions (NF-2026-03145)
- A manager is told to declare a project's SDKs when it sets the project up, with the file format in the message

## 0.13.51 — 2026-12-24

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

## 0.13.50 — 2026-12-24

A local build; its changes are released with 0.13.55.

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

## 0.13.49 — 2026-12-24

### Fixed

- Worker regex code search never works on Windows: its matcher processes hang on the MCP request pipe (NF-2026-03122)

### Changed

- Remove the post-accept background neighbour sweep: hours per run, 57 of 65 red, almost never a usable cause (NF-2026-03118)
- Remove the function-level and native accept re-validation: a moved HEAD or a manager correction re-runs the declared rows (NF-2026-03121)

## 0.13.48 — 2026-12-24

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

## 0.13.47 — 2026-12-23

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

## 0.13.46 — 2026-12-22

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

## 0.13.42 — 2026-12-20

### Added

- Bundles runtime 0.13.42 (0.13.39, 0.13.40 and 0.13.41 were local builds only): neighbour tests and quality checks reuse their results while their inputs match, accept carries over declared validation rows whose inputs did not change, detached accept jobs can be read and restarted by job id and restart by themselves after a server restart, and host jobs resume after a restart.
- A manager tool builds a hash-verified correction patch, and a repository can record a confirmed LOW finding as debt instead of sending the card back.
- Faster task store reads (new indexes, duplicate indexes dropped), repository-registered SQLite index-audit and query-plan tools, reviewer and worker recovery after an MCP server restart, tool recipes seeded at Init Repo and on the first manager bootstrap, and a review-and-accept lifecycle guide.

### Fixed

- An accept interrupted by a restart keeps its correction, a correction-accepted card unblocks its dependants, a card waiting on quota can move to another lane in place, reviewers explain a skipped failed candidate and fall back past lanes that fail authentication, registered toolchains reach sandbox validation, and the process event history no longer grows without limit.
- Parallel launches no longer queue behind one lock, a promotion merge keeps both sides of concurrent inserts, replays and resource polls survive a transient write-lease timeout, and a high-risk detached accept without confirmation is refused at once.
- An expired starting reservation without a process id no longer holds a reviewer slot, reviewer launch accepts the `worker_id` spelling of a runner, and a reviewer parked on quota resumes when the quota resets.
- OpenCode Go runs more than one process at a time (no provider is capped by default), and a recipe's optional text parameter may be empty.
- The dashboard no longer hangs periodically: its snapshot is rebuilt only when task, NeedFix, roadmap or skill data really changed, and the task store indexes it reads are installed on existing stores.

## 0.13.38 — 2026-12-17

### Added

- Bundles runtime 0.13.38 (0.13.37 was a local build only): `accept_review` returns at once and reports by callback, the auto-accept lane earns autonomy from a clean-accept streak, a recent-accept clobber detector guards accepted work, and reviewer lenses can be evaluated against recorded history.
- The extension finds or provisions Python itself instead of failing on a missing `py` launcher.

### Fixed

- Accept and validation: the neighbour test stage is bounded (at most 12 files per card, one wall-clock budget, finalization results reused, the size-ratchet test always included), the test-impact map stays alive, and validation trees keep canonical git state and seed only tracked files.
- Idle cost: the MCP server no longer re-reads the process-event ledger and its archives, archives have retention, and the dashboard snapshot stops re-running full aggregates and re-resolving the repository root.
- Dashboard: the Outcomes row counts cards with clear labels, and "! Route" no longer shows for a live Claude manager.
- Storage and launch: stranded and long-blocked worker trees are reclaimed, launch refuses on a nearly full disk, and the Windows AppContainer lane grants the adapter's temp, state and build directories.

## 0.13.36 — 2026-12-15

### Added

- Bundles runtime 0.13.36: the idle MCP server no longer burns CPU in the storage janitor's reviewer check, and launch phase timings record CPU time beside wall time.

### Fixed

- Workers: the exit preflight rehearses ruff, `git diff --check` and the OS-dependency boundary ratchet before the worker exits, a base-green neighbour test is amended into the card once, and a module near its size ceiling gets a sibling destination at create time.
- Accept and validation: accept uses the test-impact lane again, each changed module's primary test file always runs, failing test ids come from the full output stream, a red base is reported as environment-blocked instead of sent back to the worker, and Linux validation no longer turns red when tests write to `/tmp`.

## 0.13.35 — 2026-12-14

### Added

- Bundles runtime 0.13.35: workers can build native projects inside the Windows AppContainer sandbox — C/C++ with CMake and C# offline with dotnet are measured end to end by a real-spawn canary, the toolchain gets a read-and-execute grant that sandboxed files cannot steer, and an LLVM driver that cannot start in the container is refused by name before launch.

### Fixed

- Accept: the accept lock covers only promotion so different cards validate at the same time, cheap static checks run first, the lock wait is bounded, preview and accept agree on the risk tier, and a high-risk accept reuses the neighbour verdicts of tests whose inputs did not change.
- Host stage and review: the host stage outlives the MCP process that started it, the post-accept sweep re-runs a red test once before holding auto-accept and its hold names the cause, the failing tests and the log, a reviewer that failed to launch frees its slot, and a rework resume falls back to a fresh run when the provider transcript is gone.

## 0.13.34 — 2026-12-13

### Added

- Bundles runtime 0.13.34: a worker that finds its card, write scope or environment broken reports it in one call, and the run ends as blocked with the report in front of the manager.

### Fixed

- Workers learn before they exit that a module is over its line limit or that a neighbour test is red, their prompt states each rule once and with its reason, and a reviewer on a rework round is no longer told to skip a read its report requires.
- 0.13.33 was tagged but never published, because CI failed on a timing test; everything listed under 0.13.33 below ships with this release.

## 0.13.33 — 2026-12-13

### Added

- Bundles runtime 0.13.33: manager context pruning — a rotation takes explicit keep and drop notes from the new Rotate form, the handoff carries a decision ledger, a compacted Claude Code chat is rehydrated with a bounded brief, and Claude turns are captured into Context Graph at Stop.
- A lean manager tool profile, one-call card closing, compact `review_packet` and accept replies, and reject amendments for immutable inputs and host commands.
- Source Graph indexes CMake, links SQL in JSON templates and call literals across languages, searches bodies with a bounded regular expression, and honours `deny_read` globs.

### Fixed

- Accept and finalization: unchanged validation and neighbour results are reused, heavy runs are admitted by measured host load and priority, and tests the sandbox skips run on the host stage before review.
- Dashboard: first connect is shorter, polling stops while the view is hidden, the view recovers from an extension-host restart, the manager console keeps its transcript across a session swap and a webview reload, and a processing card shows its finalizer stage.
- Review and rework: reviewer packets follow the recorded base, reviewer preparation survives its owner process, replays re-run only the red neighbour tests, and dependents of a continued card launch once its successor is accepted.
- 0.13.32 was prepared but never tagged; its changes below ship with this release.

## 0.13.32 — 2026-12-07

### Fixed

- Bundles runtime 0.13.32: accept selects neighbour tests by relevance instead of by count (anything uncertain still fails closed to the capped tier), and task detail never blocks on a cold `PRAGMA quick_check`.
- Launch and finalization: preflight refuses unfinished dependencies before any claim or spend, recoverable provider quota refusals park the card until the reported reset, every validating workspace runs `workspace_prepare`, and failure summaries keep every diagnostic line.
- Accept and review: promotion merge honours `.gitattributes` `merge=union`, `recover_blocked_rework` accepts glob-matched retained paths, a validation-only reject on a replay is refused up front, and reviewer packets keep a digest for every omitted data file.
- Source Graph and memory: a lean `mode="lines"` read, BM25-ranked AI Memory search with a relevance floor, and a bootstrap hint that names only what is missing.

## 0.13.31 — 2026-12-06

### Fixed

- Bundles runtime 0.13.31: worker supervisors detach from the MCP server process tree so live workers survive a VS Code window reload and are re-adopted on restart.
- Validation and finalization reliability: validation rows track progress evidence with configurable per-repo stall/backstop windows, hung finalization unwinds cleanly via cooperative cancel, Windows temp disposal clears read-only git objects without turning passing gates into `finalize_failed`, combined-tree validation ignores submodule gitlinks, and concurrent neighbour runs respect the per-run core budget.
- Source Graph and callbacks: `bodygrep` stream-scans explicitly targeted oversized files, `symbols` binds rows to query tokens (or labels `scope=file_fallback`), `focus` down-ranks vendored third-party paths below equal-score first-party matches, and `manager_callback_watch --follow` rides out transient `callback_store_not_ready` errors.
- Dashboard: the Tasks inspector no longer overlaps the task list in the fixed-height workspace.

## 0.13.30 — 2026-12-04

### Added

- Bundles runtime 0.13.30: live worker steering lets a manager correction reach a running worker without killing it; a release cut snapshots the tracked roadmap, NeedFix, AI Memory and KB stores and refuses and restores on a row regression.
- Dashboard: a Development Rules window lists every rule and the manifest facts, and the top panel stays fixed while only the Tasks workspace scrolls.

### Fixed

- `roadmap_transition` completes an outcome whose task link was lost by citing the verified commit; `accept_review` lets an admitted correction of a `validation_failed` candidate past the deterministic gate; the quality gate's pytest child gets a short in-repo `--basetemp` and no longer inherits the server's repository binding.
- Self-recovery: a late callback ack is accepted instead of `batch_not_inflight`, a reviewer that times out is relaunched once on a different model, a launch reply no longer says `running` for a dead worker, the callback watcher follows by default, and background test children run at below-normal CPU priority.
- Card contracts: `allowed_writes` globs work with development rules, a one-command bugfix card satisfies `reproduction+regression`, and a finding on a `validation_failed` candidate can be disposed.

## 0.13.29 — 2026-12-04

### Added

- Bundles runtime 0.13.29: the independent reviewer judges changed lines against the repository's own development rules, `aiworkhub_manager_development_rules` shows and validates that manifest, and manager bootstrap says on first contact whether the repository declares rules and quality checks.
- Source Graph `impact` says whether its caller list is complete (`result_state`, `incomplete_reason`) instead of a confident zero; the doctor names the repair tool for each `processing` card whose worker died; SDLC metrics report accepted tasks per hour.

### Fixed

- A dead owner's promotion marker no longer blocks promotion (one owner, identified by pid and start ticks), stranded callback batches are reclaimed, and an extension root the AppContainer sandbox cannot stat no longer crashes preflight.

## 0.13.28 — 2026-12-04

### Fixed

- Bundles runtime 0.13.28: a lens reviewer that the hub measured as never reading the candidate is replaced automatically by one stronger reviewer, on another adapter or else the next model on the same adapter.
- A `reviewer_could_not_inspect` blocker names why the reviewer is blind, and each reviewer's `per_lens` row keeps its own state when another reviewer for the lens reports.
- A green env-skip validation row that is not routed to the host stage says why, and the skip audit falls back to the creation manifest on any Git failure.

## 0.13.27 — 2026-12-03

### Changed

- Obsolete runtime generations are pruned automatically in the background after activation; they go to the 7-day undo batch, and the current, the latest 3 and every leased generation stay.

### Fixed

- Bundles runtime 0.13.27: accept neighbour runs receive the full parametrized test id and select tests that stub a changed symbol by name, a `manager_correction` re-runs a failed host validation stage, and validation auto-rework does not relaunch for failures outside `allowed_writes`.
- A clean reviewer whose audit key is gone is no longer reported `could_not_inspect`, a reviewer of a `validation_failed` card gets its evidence packet and a refused reviewer preparation is not relaunched, and a `validation_only` reject replays even after a `candidate_code` terminal.
- A `manager_correction` can land on a card whose only failure is the quality gate, and the phase timeline measures the manager wait on every lane, auto-accept included.
- The manager console renders every recorded event type; the refresh-interval leak, the VS Code LM consent cache and oversized-response diagnostics are fixed.
- Claude CLI workers: auth preflight, effort policy and AppContainer fixes; a worker in the AppContainer lane no longer gets a shell tool that reported false success.
- `release_cut` again runs only the tests a change reaches instead of the whole suite.

## 0.13.26 — 2026-12-03

### Fixed

- Bundles runtime 0.13.26 (0.13.25 was never tagged): a reviewer that read the candidate is no longer called blind on missing telemetry alone and a blind verdict names its cause, reviewer callbacks name their target card, and the review packet always lists the changed paths.
- `manager_correction` can lift a confirmed HIGH finding, create and delete files, applies across CRLF/LF, and is checked by `accept_preview`; a blocking `code_quality` finding can be dismissed or corrected.
- `reject_review` takes `validation_only=true` without spending the reject cap, warns before the reject that continues a card, and a `base_drift` reject of a replay replays again on a moved base.
- Validation rows can set allowlisted environment variables (`QT_QPA_PLATFORM=offscreen`), one row can serve both bugfix roles, and the receipt names the interpreter that ran.
- `release_cut` ends a hung suite with a stack dump, resumes a killed suite from the unfinished nodes, and runs only the tests a change reaches.
- Windows validation: PowerShell 5.1 runs in FullLanguage in the AppContainer validation lane, `bash`/`sh`/`wsl` command heads are refused before spawn, and a host-stage failure written by an older implementation is re-run.
- Overlapping `allowed_writes` between worktree cards is advisory; extensionless shebang scripts are reviewed and measured, and tracked dot-paths such as `.github/**` are readable.

## 0.13.24 — 2026-12-02

### Fixed

- Bundles runtime 0.13.24: worker Source Graph `file` mode serves a confined, bounded raw window for unindexed files and `read_roots` paths, so OpenCode workers (no native read tool) can read the files their card names.
- `read_roots` cards no longer fail with `authority_source_graph_db_unreadable`: the sandbox grants read access to the worker-read authority databases.
- The Claude advisor applies to the resolved executor model, and each run records `advisor_call_count`, `advisor_cost_usd` and `executor_model_source`.

## 0.13.23 — 2026-12-01

### Fixed

- Bundles runtime 0.13.23: host validation failures show per-command logs, executable and `PATH`; dead editor-bridge reviewer routes trip the route circuit; worker Source Graph works on `read_roots` cards; a clean reviewer is no longer reported blind after the review chain archives it.

## 0.13.22 — 2026-12-01

### Fixed

- Bundles runtime 0.13.22: the host validation stage keeps its scratch under a short in-repo root so Windows path limits no longer fail correct candidates; task creation refuses a `{python}` validation head; the Claude advisor setting is per project.

## 0.13.21 — 2026-11-30

### Added

- Dashboard Settings: a Claude advisor control picks the advisor model, or turns it off, from the WorkHub panel.

### Fixed

- Bundles runtime 0.13.21: the callback dispatcher survives a legacy `callback_outbox` UNIQUE collision and reports the reconcile error with host paths redacted; a reviewer verdict needs a Source Graph read of a changed path.

## 0.13.20 — 2026-11-30

### Added

- `aiworkhub.claudeAdvisorModel` setting picks the Claude advisor model, and its use is measured.
- Bundles runtime 0.13.20: KB and AI Memory sync between two machines; a provider-neutral manager mailbox with an OpenCode route.

### Fixed

- Bundles runtime 0.13.20: worker `read_roots` work under Linux Landlock; bodygrep reports an incomplete scan instead of a silent partial result; the accept gate keeps the security lens and the bound reviewer set; `no_change_needed` dispositions are honoured; a constant reviewer report no longer demotes a provider to 0.0; `task_create` refuses a `deny_read` glob beneath an outside or cyclic directory link and names the link.

## 0.13.19 — 2026-11-29

### Added

- Dashboard: a header button next to Refresh collapses and expands the status tiles; the collapsed Manager Chat "Expand" control stays reachable below 900px.

### Fixed

- Bundles runtime 0.13.19: accept retry reuses unchanged passing validation rows; a new canonical base earns a new automatic validation replay; uncommitted owner files seeded into a worker are named and refused before validation; an empty reviewer report without inspection evidence no longer counts as verified; Source Graph file mode finds files added after indexing; parallel AppContainer validation no longer loses git `getcwd`.

## 0.13.18 — 2026-11-28

### Fixed

- Bundles runtime 0.13.18: Linux Landlock validation names why chmod has no metadata broker (WSL seccomp listener `EBUSY`) and the real broker tests skip there; reviewer preparation skips a stale literal `read_first` path instead of failing forever; a large single-file candidate gets a bounded diff-aware reviewer packet; Source Graph keeps one durable cross-process writer per repository; `needfix_convert` never adopts an unrelated card for a reused NeedFix id.

## 0.13.17 — 2026-11-28

### Fixed

- Bundles runtime 0.13.17: the release cut widens an unmapped changed path by the tests that name it instead of running the full suite, and a rerun resumes from the failed test nodes; after a manager-console session rotation the successor runs one automatic continue turn from its handoff and callbacks keep waking the active session; a truncated failing-check summary keeps the lines that name the failure; every seat's instructions carry the "Incremental by default" principle.
- Bundles runtime 0.13.17 Linux and hosted-project fixes: no virtual `Z:` drive is ever defined; validation accepts `cmake -D` host paths beneath a card's `read_roots` and `ctest` build dirs made by an earlier `cmake -B` row; Node validation rows get the extension's repository assets; non-Python cards classify as `custom_validation`; blocked-card recovery accepts candidates that delete files; the Linux worker sandbox enforces a read allow-list; host-local AIWorkHub files stay out of a hosted repo's git; OpenCode workers get their tools again.

## 0.13.16 — 2026-11-27

### Fixed

- Bundles runtime 0.13.16: NeedFix and Roadmap MCP tools are registered under `aiworkhub_`-prefixed names (old names stay callable as deprecated aliases until 0.14.0); both stdio servers negotiate the MCP `protocolVersion` up to `2025-11-25` and list tools sorted with cache hints and annotations; single-key process-ledger lookups read a per-archive key index instead of scanning the whole rotated history (the dashboard server had streamed 2.4 GB at about 1.2 cores); the quality gate fills `vscode-extension/` into sparse validation trees, so `extension-regression` runs on extension cards.
- Bundles runtime 0.13.16 MCP `2026-07-28` support: both stdio servers answer stateless requests (`server/discover`, per-request protocol version, `resultType`), and with the Tasks extension a worker launch is an MCP task that clients poll with `tasks/get` and stop with `tasks/cancel`; `initialize`-era clients are unchanged.

## 0.13.15 — 2026-11-26

### Fixed

- Bundles runtime 0.13.15: on Linux the callback-watcher command names the exact interpreter and `PYTHONPATH`; the process-event ledger stops re-appending unchanged status rows and compacts duplicate history (2.3 GB measured); red finalization neighbour tests stop a card before review and name the failed tests; queued auto-review, callback finding-count, reject-lesson and worker `bodygrep` overlay fixes; on Windows the `opencode models` probe no longer leaves a process that locks the caller's directory.

## 0.13.14 — 2026-11-25

### Fixed

- Manager Chat panel: no wake for a card that is already terminal and no redelivered wake; the session rotates before the provider's auto-compaction point; a turn's teardown stops the worker supervisors it launched on Windows; a Claude turn no longer ends early on an injected task notification.
- Callbacks for a card created by a Claude or Codex session stay on that session instead of moving to the Manager Chat panel.
- Bundles runtime 0.13.14: terminal task worktrees, worker logs and earlier releases' test scratch are reclaimed (tens of GB measured on long-running hosts); a workspace path that is not a git toplevel is refused instead of registering worktrees in an enclosing repository; review replay, review packet, accept, task lifecycle and adapter routing fixes; smaller completion-inbox replies and cheaper task hygiene scans.

## 0.13.13 — 2026-11-24

### Fixed

- Manager Chat panel works when Claude is the selected coordinator: messages no longer fail with `verified_manager_identity_required`, because the panel is verified through its window's bound route.
- Bundles runtime 0.13.13: the accept-time host validation stage keeps its pytest scratch under `.aiworkhub/temp`, so host-stage runs no longer fail with `gc_workspace_shape_mismatch`.

## 0.13.12 — 2026-11-23

### Fixed

- Bundles runtime 0.13.12: automatic quality reviewers no longer launch a second reviewer for a lens that already has one, check the adapter before starting a process, and never run against a rejected candidate; concurrent reviewers of one candidate keep their Source Graph overlay; `dotnet run` works in the Windows AppContainer worker; `review_packet` stays within `max_bytes`; an oversized rework overlay no longer fails the relaunch; a byte-identical rework replay reuses its predecessor's verified reviewers; the sparse toolchain fill leaves no files in the sealed review worktree; the task reconciler reports memory peaks per scan phase.

## 0.13.11 — 2026-11-23

### Fixed

- Bundles runtime 0.13.11, which carries all of 0.13.10 (tagged but not published after one Python 3.14 CI test failed) plus that test's fix.

## 0.13.10 — 2026-11-23

### Fixed

- Bundles runtime 0.13.10: on Linux the MCP server no longer peaks at 5–6.9 GB under review traffic (card evidence stops storing the full-repository tree baseline and card scans stream rows); reviewers read new, large and unindexed files; a worker still producing output is never killed by the deadline; the Manager Chat Claude seat gets the manager tools it needs to close review callbacks. Includes all of 0.13.9, which was cut but not published.
- Dashboard: the first snapshot appears sooner — the reader reuses unchanged cost and history series, never waits on CLI readiness probes, resumes transcript usage from its cache and shares the in-flight launch preflight; a late snapshot reply after a timeout is painted.

## 0.13.9 — 2026-11-22

### Fixed

- Bundles runtime 0.13.9: on Linux the MCP server caps glibc malloc arenas and trims the heap after every request, so it no longer grows to gigabytes; the bubblewrap worker sandbox publishes the coordinator Python runtime, so workers get their AIWorkHub tools when Python lives outside `/usr`; the doctor heap census no longer freezes on a large heap. Includes all of 0.13.6–0.13.8, which were tagged but not published; their Linux CI failures are fixed.

## 0.13.8 — 2026-11-21

### Fixed

- Bundles runtime 0.13.8: Claude CLI user-role text (compaction summary, interrupt notices, hook output) never renders as a Manager Chat reply, and the CLI's own context compaction rotates the session into a clean successor. Includes all of 0.13.6 and 0.13.7, which were tagged but not published; their Linux CI failure is fixed.
- Manager Chat: a `provider_compacted` event renders as a "Provider compacted context" marker row.

## 0.13.7 — 2026-11-21

### Fixed

- Bundles runtime 0.13.7: Manager Chat ends a turn at the provider's terminal event, kills the whole CLI process tree on stop (including a stop right after send), and reports a provider error as an error. Includes all of 0.13.6, which was tagged but not published.
- Dashboard: a snapshot reply that arrives after the soft budget is painted instead of dropped, and Retry on a live reader joins the in-flight snapshot instead of killing it; only a request past the hard cap marks the reader hung. The identity panel shows a running Claude Code manager as ✓ Route / ✓ Callback.

## 0.13.6 — 2026-11-21

### Fixed

- Bundles runtime 0.13.6: Manager Chat reports an empty turn as an error, delivers every finished card to the chat that launched it, keeps busy/idle state and message echoes correct, and keeps the running turn alive when the panel or editor tab closes.

## 0.13.5 — 2026-11-17

### Fixed

- Bundles runtime 0.13.5: hub mail discovery retries its probe until the deadline, so a single lost UDP datagram no longer finds zero hubs.

## 0.13.4 — 2026-11-17

### Fixed

- Bundles runtime 0.13.4: the manager can cancel a doomed claimed rework and amend it in one call, validation reworks that cannot pass are held instead of burned, environment-skipped validations are no longer green, and validation lanes share one ccache.

## 0.13.3 — 2026-11-16

### Fixed

- Bundles runtime 0.13.3: the dashboard runs in its own process isolated from the MCP server, reviewer lenses run in parallel, and accept no longer fails on canonical files leaked into a review worktree.

## 0.13.2 — 2026-11-16

### Fixed

- Bundles runtime 0.13.2: dead finalizers and silent validation stalls end cards instead of hanging them, worker prompts carry a bounded project context, and Source Graph text search and the dashboard snapshot are faster.

## 0.13.1 — 2026-11-14

### Fixed

- Bundles runtime 0.13.1: opening a task no longer hangs on "Loading task" after a host error, timeout or reconnect, Flutter validation no longer hangs in the sandbox, and the MCP tool surface is smaller.

## 0.13.0 — 2026-11-14

### Fixed

- Bundles runtime 0.13.0: quality reviewer launches no longer time out in repositories with many untracked files, the dashboard snapshot uses half the memory, and Claude workers get a smaller tool catalogue per turn.

## 0.12.99 — 2026-11-14

### Fixed

- Bundles runtime 0.12.99: reliable callback watching and review-waiting reporting, a visible accept in-flight lock, VS Code LM worker no-progress and reroute fixes, Flutter/Dart cards inside Windows AppContainer, and safer finalize cleanup.

## 0.12.98 — 2026-11-13

### Fixed

- Bundles runtime 0.12.98: Linux Landlock read roots and an enforced `deny_read` list for workers, a background hub host validation stage before accept, card materialize globs, manager amend/correction tools, and the README rewrite.

## 0.12.97 — 2026-11-11

### Fixed

- Bundles runtime 0.12.97: a manager-verified NeedFix resolves in one call from any open status, the staleness sweep covers every open row, and a card that names an active NeedFix in prose must declare it with `Resolves:` or `Refs:`.

## 0.12.96 — 2026-11-10

### Fixed

- Bundles runtime 0.12.96: worker Live Output renders as a chat for Claude, Codex and OpenCode workers, and a valid provider event never shows as "Unparsed provider line".
- The dashboard recovers by itself after an extension-host stall, Manager Chat Stop reliably ends the turn, and an infrastructure reject replays the retained candidate with no model run.

## 0.12.95 — 2026-11-09

### Fixed

- Bundles runtime 0.12.95: Manager Chat rows no longer shift while a turn streams, tool runs are grouped with readable titles, thinking starts collapsed, assistant text uses the full width, queued sends are visible, and Stop sits in the composer.
- A manager turn stops on stalled output instead of a fixed hour, Source Graph compacts its staged copy and no longer indexes scratch overlays, accept reuses a recorded validation when HEAD moved only outside its closure, and a reject after a failed accept is classified from the failure's evidence.

## 0.12.94 — 2026-11-08

### Fixed

- Bundles runtime 0.12.94: on Linux a sandboxed worker can run cmake, ninja and the linker in its own temp directory, cards that need a native toolchain or a shell are no longer routed to the VS Code LM adapters, the known-bug gate blocks only on findings a candidate introduces, and `request.json` has one shared size bound.
- Fewer manager tokens per card: review callbacks carry a compact review digest, task status and show default to a ~2 KB brief view, and a NeedFix converts to a card in one call.

## 0.12.93 — 2026-11-07

### Fixed

- The dashboard no longer shows "Dashboard snapshot delayed (mcp_request_timeout)" every few minutes: the decision-count query that took 5-8 s on every snapshot now takes 0.06 s, and a delayed snapshot is shown under its own heading instead of "MCP connection unavailable".
- Bundles runtime 0.12.93: auto-rework stops relaunching a candidate byte-identical to the one that just failed, tool descriptions name only tools that exist on the same MCP profile, and the background callback watcher scans seed-eligible cards at most once per 30 s.

## 0.12.92 — 2026-11-07

### Fixed

- Bundles runtime 0.12.92: on Linux and macOS a read-only task-database open no longer drops the process's SQLite locks (the intermittent `disk I/O error`), storage errors are named `canonical_db_unavailable:<SQLITE_*>`, `aiworkhub_doctor_diagnose` lists the processes holding the task database, and compaction no longer builds the database copy in memory.

## 0.12.91 — 2026-11-06

### Fixed

- Republishes 0.12.90, whose GitHub release was blocked by a test timing assumption on the Linux and macOS CI runners. The bundled runtime is unchanged.

## 0.12.90 — 2026-11-06

### Changed

- Bundled runtime 0.12.90: much lower memory use. The plan snapshot, dashboard and workforce catalog read a narrow projection of each task card (one read peaks at about 160 MB instead of 1.5 GB), `needfix_list` no longer loads every card to show one page, the reconciler's attribution pass no longer decodes every accepted card (about 90 MB instead of 1.5 GB per pass), the extension keeps one MCP server per owner and reaps it on dispose, and the process-ledger read uses a persisted checkpoint. The full list is in the repository CHANGELOG.

### Fixed

- The built-in Manager starts again on the `codex_cli` backend; its Codex `config.toml` was missing the MCP server `command` (GitHub #33). The callback docs now say which chats are woken automatically: the built-in Manager and Claude Code are, a Codex sidebar chat is inbox-only.

## 0.12.89 — 2026-11-06

### Changed

- Bundled runtime 0.12.89: an opt-in auto-accept lane for clean low- and medium-risk cards, a Stop hook that keeps the Claude Code manager from ending a turn while review cards wait, task-store compaction so the database stops growing with every card, and a deadline on finding reproduction so dispose calls no longer hang. The full list is in the repository CHANGELOG.

## 0.12.88 — 2026-11-05

### Changed

- Bundled runtime 0.12.88: long tools such as accept review send progress heartbeats so the client no longer aborts them, accept and finalization reuse validation that already passed, and dashboard snapshots stop repeating probes and per-read checks. The full list is in the repository CHANGELOG.

## 0.12.87 — 2026-11-05

### Changed

- Bundled runtime 0.12.87: closed requests' worktrees are reclaimed instead of accumulating, background scans and task reads stop repeating work, and manager tools normalize fillable arguments instead of refusing them. The full list is in the repository CHANGELOG.

## 0.12.86 — 2026-11-04

### Changed

- Bundled runtime 0.12.86: MCP reconnects under host load get their tool list quickly (cached tool schemas and a deferred startup sweep), Source Graph incremental builds no longer run for hours, and the reconciler and dashboard stop repeating work on every pass. The full list is in the repository CHANGELOG.

## 0.12.85 — 2026-11-03

### Changed

- Bundled runtime 0.12.85: nothing outside the repository (temp, caches and leases live under the repository runtime root), failing validations return to the same worker automatically, a faster MCP server start and incremental Source Graph resolvers, a 120-second deadline on worker Source Graph calls, review decision packets, a declared high-risk card keeps its security review, and fixes for stuck launches, accepts and callbacks. The full list is in the repository CHANGELOG.

## 0.12.84 — 2026-11-02

### Changed

- Bundled runtime 0.12.84: WorkHub Mail is temporarily switched off (the LAN listener never starts), reviewer findings can carry a runnable reproduction with a signed receipt, project `tools/` scripts are seeded as versioned recipes, Windows sandbox drive letters no longer appear in the owner's session, scratch lives in the repository under `.scratch/`, a restored manager chat attaches read-only, and fixes for stuck accepts, launches, finalize and lease waits. The full list is in the repository CHANGELOG.

## 0.12.83 — 2026-11-01

### Fixed

- Bundled runtime 0.12.83: a non-claiming callback watcher for direct-chat managers, host-wide heavy-run slots for recipe runs and validation batches, recipe memory-budget fixes, and fewer stuck accepts (expired reviewer reservations, lease timeouts that name their holder). The full list is in the repository CHANGELOG.

## 0.12.82 — 2026-10-31

### Fixed

- Bundled runtime 0.12.82: a shorter manager tool list (129 instead of 181; unlisted tools stay callable), Manager Chat polls that stay under the MCP timeout, and accept-gate reuse of a recipe run bound to the exact candidate. The full list is in the repository CHANGELOG.

## 0.12.81 — 2026-10-31

### Fixed

- The Manager Chat send queue is height-bounded and scrolls, so a long pending send no longer covers the whole panel.
- Bundled runtime 0.12.81: compact rework-overlay file reads, capped-card continuation for NeedFix-converted cards, and usage guidance on the profile/preflight/health tools. The full list is in the repository CHANGELOG.

## 0.12.80 — 2026-10-30

### Changed

- Bundled runtime 0.12.80: the worker project context carries AI Memory and KB rows whole and decoded (-14% on a measured bundle), and worker usage records attribute tool-result bytes per tool. The full list is in the repository CHANGELOG.

## 0.12.79 — 2026-10-30

### Fixed

- Manager Chat panel: polling survives repository-binding changes and errors, Stop and Rename work, messages send in order with Sending rows, the cursor resets when a session disappears, and the draft, input history and scroll-to-latest are kept; switching repository stops the previous manager loop.
- Bundled runtime 0.12.79: Manager Chat no longer rotates sessions in a spiral or reopens a rotated one (NF-2026-01873), parks on provider limits instead of retrying every 5 minutes (NF-2026-01874), and worker Source Graph calls during a rework reuse the prepared overlay view (NF-2026-01875). The full list is in the repository CHANGELOG.

## 0.12.78 — 2026-10-30

### Added

- Bundled runtime 0.12.78: sandboxed validation can run any registered compiler or a pinned container build lane (NF-2026-01842, NF-2026-01843); cards may declare `read_roots` (NF-2026-01857); `suite_vs_base` validations pass when every failure also fails on the base (NF-2026-01846, NF-2026-01868); a reject-capped card continues as a successor that inherits its sealed delta (NF-2026-01837); persisted recipes can run detached (NF-2026-01849); doctor reports the answering server process (NF-2026-01853).

### Changed

- Fewer failed launches and retries: capacity-refused launches wait in a reviewer-first admission queue (NF-2026-01844), review-ready recovery has its own short interval (NF-2026-01870), base-drift rejects never count toward the reject cap (NF-2026-01832), and accept runs neighbour and repository-invariant tests on the combined tree (NF-2026-01814, NF-2026-01840, NF-2026-01864).

### Fixed

- Worker validation runs inside the AppContainer sandbox (NF-2026-01822); a window reload or session rotation no longer kills running workers (NF-2026-01094); reviewer selection no longer parks every lens (NF-2026-01856); a manager correction can land a validation-failed candidate whose corrected bytes pass (NF-2026-01845, NF-2026-01869). The full list is in the repository CHANGELOG.

## 0.12.77 — 2026-10-29

### Added

- Bundled runtime 0.12.77: WorkHub Mail pairs machines without typed codes — discover a machine, send a pair request, compare the 6-digit SAS and accept or reject it from the notification or the Hub Mail card. The MCP surface is send, inbox and peers (NF-2026-01818, NF-2026-01827).
- Accept records a system disposition for every undecided reviewer finding (NF-2026-01828); retry economics break retry spend down by the previous attempt's terminal cause (NF-2026-01826).

### Changed

- Faster, smaller manager replies: bodygrep file cache, exact ranged file reads, a digest-folded plan snapshot, incremental reconciler and metrics-ledger scans, and bounded default usage-report and workforce-catalog replies (NF-2026-01819, NF-2026-01820, NF-2026-01821, NF-2026-01825, NF-2026-01829, NF-2026-01830).

### Fixed

- Accept runs validations once (NF-2026-01317), stale review overlays are swept (NF-2026-01824), reviewers skip routes with an open failure circuit (NF-2026-01588), the tool guard lets Read through for git-ignored files (NF-2026-01737), and the `hub_mail_peers` tools are annotated as writes.

## 0.12.76 — 2026-10-29

### Fixed

- Bundled runtime 0.12.76: a Claude Code chat whose MCP server runs under the stable launcher's supervisor keeps its Claude manager seat; card creation and semantic edit no longer refuse with `manager_identity_required` / `manager_route_unverified` (NF-2026-01816).

## 0.12.75 — 2026-10-29

### Fixed

- Bundled runtime 0.12.75: Codex is one manager provider among several and a Claude Code chat is never granted a Codex identity (RM-2026-00082); reviewer prewarm works for C++ candidates and for candidates that delete files (NF-2026-01801); Source Graph indexes MSBuild project files (NF-2026-01807); `forbidden` bounds writes only (NF-2026-01805); `doctor_diagnose` fails on a manager route mismatch (NF-2026-01802). The full list is in the repository CHANGELOG.

## 0.12.74 — 2026-10-28

0.12.73 was tagged but never published (a Source Graph daemon test failed on Python 3.14); 0.12.74 ships everything under 0.12.73 plus this fix.

### Fixed

- Bundled runtime 0.12.74: the Source Graph daemon Windows writer-identity test no longer depends on test order (NF-2026-01798).

## 0.12.73 — 2026-10-28

### Added

- WorkHub Mail popup: listener status with Start/Stop, "Pair this machine" (shows code and address) and "Pair with another machine" (address, code, TLS); every write goes through a confirm-gated dashboard tool (NF-2026-01783).
- The dashboard's own MCP child now runs with `AIWORKHUB_MCP_SURFACE=dashboard` instead of the server default, so it keeps its tools if that default changes. LLM client configs still get `manager`, and workspace repair now also resets a `dashboard` or unknown value there to `manager` (RM-2026-00078).

### Changed

- The Marketplace description and keywords say what the extension does: an AI manager that runs Claude Code, Codex and Copilot as workers.

### Fixed

- Bundled runtime 0.12.73: MCP tool profiles with an off-profile refusal that names where a tool is served (RM-2026-00078); Source Graph `mode=diff` (NF-2026-01789); ToolAnnotations on every MCP tool (NF-2026-01788); a reviewer killed by a transport cancellation is retried on another route (NF-2026-01772); AppContainer validation temp and exec scratch paths (NF-2026-01795, NF-2026-01796); reject_review no longer raises on a post-commit reviewer cleanup error (NF-2026-01764). The full list is in the repository CHANGELOG.

## 0.12.72 — 2026-10-28

0.12.71 was tagged but never published (a WorkHub Mail test failed on Python 3.14); 0.12.72 ships everything under 0.12.71 plus these fixes.

### Fixed

- Bundled runtime 0.12.72: the WorkHub Mail JSON-depth quarantine test passes on Python 3.14 (NF-2026-01779); dependency autolaunch follows a superseded dependency to its live successor (NF-2026-01776) and never counts a bare claim as a launch, and a `launch_never_started` episode is retryable (NF-2026-01777); the audit ledger counts a torn UTF-8 line as malformed instead of raising (NF-2026-01691); a Windows sandbox drive another live launch still stands on is never unmapped by another launcher's cleanup (NF-2026-01715); a dependency-ready child is launched through the real worker launcher instead of a bare claim (NF-2026-01780).

## 0.12.71 — 2026-10-28

### Added

- The dashboard WorkHub Mail popup shows the inbox, quarantine, connected machines and listener status.
- Bundled runtime 0.12.71: signed hub-to-hub WorkHub Mail with quarantine and manager tools, over a LAN transport with one-time pairing, per-peer HMAC-signed requests and store-and-forward (RM-2026-00079); `aiworkhub_agent_accept_review` commits the promoted paths itself; the `aiworkhub.operator.posix_replay` recipe runs the suite on Linux through WSL; a quiet read-only reviewer gets one hedge attempt on a distinct route (NF-2026-00823); `aiworkhub_claude_callback_wait` watches named requests read-only when another route owns the callback lane (NF-2026-01769).

### Fixed

- Bundled runtime 0.12.71: Source Graph pages on UTF-8 boundaries with a signed byte offset (NF-2026-01768); recipe JSON as UTF-8 bytes on a legacy code page (NF-2026-01770); `aiworkhub_task_create` refuses `allowed_writes` the development rules would refuse (NF-2026-01766); Landlock forkserver on Python 3.14 (NF-2026-01767); a pid-null reviewer reservation with a dead owner retires at once (NF-2026-01763); gitignored validation inputs are hydrated into worker trees (NF-2026-01396); a dismissed `process_limit` finding no longer blinds the lens (NF-2026-01762); an opencode `worker_id` folds onto its `execution_runner` on reroute (NF-2026-01761); a worker worktree root another registered repository owns is refused, and a predecessor stranded there relaunches from its sealed delta (NF-2026-01765); WorkHub Mail writes and platform checks go through `platform_io` (NF-2026-01774); the Landlock short private `TMPDIR` is minted once per validation batch (NF-2026-01775).

## 0.12.70 — 2026-10-27

### Added

- Bundled runtime 0.12.70: `aiworkhub_manager_source_graph_query` reads a review_ready candidate's sealed changed files through `request_id`, read-only and fail-closed on drift (NF-2026-01745).

### Changed

- The dashboard Semantic Edit dialog opens on the coverage rate with measured and unmeasured run counts, a six-stat grid and a per-runtime table (NF-2026-01755).
- Bundled runtime 0.12.70: managed instructions name `scripts/manager_semantic_edit.py` only in a repository that has it (NF-2026-01743).

### Fixed

- Bundled runtime 0.12.70: semantic edit takes one anchor for a single-line range (NF-2026-01743); runtime temp GC keeps a deferred launch's directory (NF-2026-01738); Landlock `SemLock` rule beneath `/dev/shm` (NF-2026-01740); Python quality checks inside the AppContainer lane (NF-2026-01752); a zero-change operational death reroutes in place (NF-2026-01747); one `subst` drive basis for a repository and its child (NF-2026-01751); a quality reviewer launch needs the exact target request id (NF-2026-01748); `confirm_high_risk` is never owner approval (NF-2026-01742); Gemini-portable worker MCP `inputSchema`s (NF-2026-01750); changed hunks past the reviewer segment cap fold (NF-2026-01746); an over-cap successful predecessor carries into rework through sidecar blobs (NF-2026-01739); an opencode run that writes its tool calls as text is retried on another route (NF-2026-01749).

## 0.12.69 — 2026-10-27

### Added

- Bundled runtime 0.12.69: `roadmap_list` and `roadmap_snapshot` fold long bodies to their size and hash unless `full=true` (NF-2026-01726).

### Changed

- The dashboard reads each snapshot source once per refresh, and an idle refresh exchanges section digests and redraws only the sections that changed (NF-2026-00633, NF-2026-01731).
- Bundled runtime 0.12.69: MCP tool results carry their payload once (NF-2026-00715); worker launches memoize the import closure (NF-2026-00993); one batch card read per completion-inbox bucket (NF-2026-00632); seeded reviewers launch before the GC sweep (NF-2026-01730).

### Fixed

- Dashboard NeedFix transitions, archive, purge and convert ask for their reason and confirmation in the extension host, so they no longer do nothing inside the VS Code webview (NF-2026-01467).
- Bundled runtime 0.12.69: concurrent workforce catalog upserts (NF-2026-00503); Claude CLI worker MCP connect timeout (NF-2026-01717); oversized `owner_prompt` refused before the claim (NF-2026-01728); rework baseline after canonical drift (NF-2026-01452); `needfix_convert` successor id collisions (NF-2026-01727); full Python signatures in Source Graph (NF-2026-01402); a third launch of a twice-rejected contract is refused (NF-2026-00638); `supersede --by` rebinds the NeedFix (NF-2026-00871); production callers behind a same-named test double (NF-2026-00909); typed no-new-lesson dispositions (NF-2026-00899); process-tree kill without `taskkill` and across recycled PIDs (NF-2026-01733, NF-2026-01734, NF-2026-01736); combined-tree validation of a rework (NF-2026-01735); task-queue claim contention defers (NF-2026-00804); learning commit repo area (NF-2026-01744); `review_packet` for every review-ready card (NF-2026-01741).

## 0.12.68 — 2026-10-27

### Added

- Bundled runtime 0.12.68: one-call `aiworkhub_doctor_diagnose` health verdict (NF-2026-00881); AI Memory timestamps and a read-only review report (NF-2026-00882); `read_first_amendment` on `reject_review` (NF-2026-01440); each adapter records how it enforces the indexed-file Read/Write ban (NF-2026-01721).

### Changed

- Bundled runtime 0.12.68: no seat, the manager included, may Read an indexed file or Write over an existing one (NF-2026-01719, NF-2026-01720); accept reuses exactly matching combined-tree validations (NF-2026-01670); smaller single-page Source Graph replies (NF-2026-01448); SQLite temp B-trees stay in memory (NF-2026-00634); `needfix_list` folds report bodies to their size and hash unless `full=true` (NF-2026-01722).

### Fixed

- Bundled runtime 0.12.68: an opencode 402 balance refusal opens a provider-prefix circuit (NF-2026-01601); a GLM code 1308 usage limit is a recoverable quota refusal with its reset window (NF-2026-01586); GLM, DeepSeek and OpenCode workers fill the Effort column (NF-2026-01718); `agent_launch_task` accepts hyphenated provider prefixes (NF-2026-01572); `review_packet` shows the sealed reviewer findings (NF-2026-01716); a late supervisor finalization keeps an auto-accepted reviewer accepted (NF-2026-01706); reroute passes a stackdump-only husk worktree (NF-2026-01606); an oversized development-rules section is trimmed instead of refusing the launch (NF-2026-01535); a read-only card names no denied validation tool (NF-2026-01570); storage paths on a subst or linked drive (NF-2026-01714); the trusted-tool version probe retries once (NF-2026-01713); three flaky tests (NF-2026-01707, NF-2026-01712, NF-2026-01710).

## 0.12.67 — 2026-10-26

### Added

- Bundled runtime 0.12.67: Effort column on the task list (NF-2026-01698); a manager tool surface for LLM clients that hides webview-only dashboard tools and sends each result once (NF-2026-01676); automatic reroute of a card whose route has an open quota or auth circuit (NF-2026-01674); `allowed_writes_amendment` on `reject_review` (NF-2026-01641) and `recover_blocked_rework` (NF-2026-01701); inline learning close-out on accept/reject (NF-2026-01672); classified one-call replay plan for sandbox-signature validation failures (NF-2026-01671); read-only operator recipes (NF-2026-01700).
- The extension writes `AIWORKHUB_MCP_SURFACE=manager` into the LLM client configs it registers. Its own dashboard MCP child never inherits it.

### Changed

- Reasoning effort follows difficulty and risk instead of always max; reviewers run at MEDIUM, or HIGH for security, high-risk or complex work (NF-2026-01697, NF-2026-01703).

### Fixed

- Bundled runtime 0.12.67: provider account limits skip the exhausted adapter (NF-2026-01684); the AppContainer shim names asyncio/multiprocessing pipes correctly (NF-2026-01689, NF-2026-01702); leaked sandbox drive letters are reclaimed (NF-2026-01695); Source Graph file mode keeps every requested path (NF-2026-01699, NF-2026-01704); validation-only replay rebuilds a collected predecessor (NF-2026-01655); `accept_review` runs once per request (NF-2026-01626); GLM reroute through `vscode_lm` (NF-2026-01602); Claude reroute through a catalog alias (NF-2026-01709); the Effort column shows the running effort (NF-2026-01711); a small reroute receipt instead of the full card (NF-2026-01688); mid-run OAuth expiry takes the single auth retry (NF-2026-01685).

## 0.12.66 — 2026-10-24

### Added

- Bundled runtime 0.12.66: one-call semantic edit by anchored line range (NF-2026-01667); advisory contract advice for missing validation tests and ratchet headroom (NF-2026-01669); exit_preflight asks only for still-required MCP calls (NF-2026-01666); read-only triage of blocked cards (NF-2026-01673); manager-loop rotation at 100k context tokens (NF-2026-01677); exact line ranges from Source Graph file queries (NF-2026-01595).

### Fixed

- A superseded build never removes a worktree a newer build retained, and a read-only server writes no retention marker (NF-2026-01675).

## 0.12.65 — 2026-10-23

### Fixed

- Bundled runtime 0.12.65: worker worktrees survive restarts, power loss and network drops until their card closes (NF-2026-01661); a transient retry waits for the network and keeps the original timeout (NF-2026-01663); the dashboard stops resending the full manager contract (NF-2026-01664); a well-proven skill tolerates a resolved minority of negative evidence (NF-2026-01665); the stdlib MCP fallback lists tools like FastMCP (NF-2026-01642).

## 0.12.64 — 2026-10-23

### Fixed

- Bundled runtime 0.12.64: VS Code LM worker and reviewer loops stop on stalled progress instead of a fixed turn count (NF-2026-01632); runner families without an adapter mapping derive the adapter from the workforce catalog (NF-2026-01660); NeedFix conversion refuses a card whose read_first input is missing (NF-2026-01659); MCP tools publish parameter descriptions and annotations.

## 0.12.63 — 2026-10-21

### Fixed

- Bundled runtime 0.12.63: the reviewer packet accepts more than 64 changed files and records any truncated context collection explicitly (NF-2026-01633); a NeedFix stuck in `converting` without a claim can be recovered (NF-2026-00522).

## 0.12.62 — 2026-10-21

### Fixed

- Bundled runtime 0.12.62: a reviewer that automatic review already accepted stays accepted when its supervisor finalizes late (NF-2026-01625); a vanished review worktree is named in the terminal diagnostic (NF-2026-01621); `Resolves:` lines in any commit paragraph resolve their NeedFix (NF-2026-01613); detector-filed NeedFixes resolve when their signal clears and reopen when it recurs; the default worker cap follows the core count (NF-2026-01080); validation failure receipts redact only secret-shaped tokens and keep reason codes and paths (NF-2026-01075).

### Added

- A Claude Code tool-guard hook denies raw search, whole-file reads and raw edits of indexed source and names the Source Graph or semantic-edit tool to use instead.

## 0.12.61 — 2026-10-20

### Fixed

- Bundled runtime 0.12.61: storage GC sweeps aged worker scratch roots and the dashboard flags an over-cap store (NF-2026-01614); GC keeps a live request's worker temp directory after an auth-retry relaunch (NF-2026-01619); a rework that reverts an inherited path to canonical bytes is not candidate delta (NF-2026-01618); `subst` drive roots are mapped before the repository containment check (NF-2026-01594).
- The dashboard's cost ledger loads in 1.7 s instead of 5.7 s on the measured queue (NF-2026-01615, NF-2026-01616).

### Added

- Every model the OpenCode CLI lists can hold the manager seat, including `xai/grok-4.7`.

## 0.12.60 — 2026-10-20

### Fixed

- Bundled runtime 0.12.60: a worker attempt that changed nothing ends as `worker_failed` instead of reaching review (NF-2026-01596); an infrastructure rejection reroutes the card in place (NF-2026-01597, NF-2026-01600); sparse validation checkouts include `scripts/` siblings (NF-2026-01599); native OpenCode providers such as xAI launch without a custom provider block (NF-2026-01603); `opencode-go` runs one launch at a time and VS Code LM readiness refusals name the stale hosts (NF-2026-01604); cards naming dot-prefixed paths such as `.dockerignore` launch again (NF-2026-01608).
- The VS Code LM quality reviewer's read budget grows with each distinct evidence-bearing read, up to seven more, before submit is forced (NF-2026-01598).

### Changed

- The Marketplace page keeps a single "What's new" section; the release history lives in this changelog, and the release check fails when an older section is left in the README.

## 0.12.59 — 2026-10-17

### Fixed

- Bundled runtime 0.12.59: a dead VS Code LM request whose bridge-cancel home is gone closes as `finalize_abandoned` instead of looping in `reconcile_pending` (NF-2026-01574, NF-2026-01579); an ACCESS_DENIED PID counts as alive only while `EnumProcesses` lists it (NF-2026-01584); storage GC removes read-only hardlinked files and AppContainer helper temp leftovers (NF-2026-01583, NF-2026-01576).

## 0.12.58 — 2026-10-17

### Fixed

- Bundled runtime 0.12.58: the dashboard snapshot loads linked task cards in one query and reuses storage readiness (NF-2026-01577); the Claude Code transcript usage cache persists and stops LRU thrash past 512 files (NF-2026-01578); hash-pinned inherited outputs of a no-delta predecessor are credited under strict finalization (NF-2026-01553).
- Extension tests fall back to an owned OS-temp scratch root when the repository scratch base cannot be created (NF-2026-01573).

## 0.12.57 — 2026-10-16

### Added

- Bundled runtime 0.12.57: the MCP runtime runs behind one stable launcher and is hot-swapped on install, so later VSIX updates need no window reload (NF-2026-01546); the manager console renders the chat transcript bounded, escaped and only when it changed.

### Fixed

- Bundled runtime 0.12.57: compact default projections for `task_cost_ledger`, `manager_workforce_catalog` and `task_recover_blocked_rework` (NF-2026-01562, NF-2026-01566); zero-change candidates skip the review chain and a reviewer survives the orchestrator archiving its own card (NF-2026-01571, NF-2026-01544); skill matching, `bodygrep` scoring, Source Graph refresh hand-off, roadmap outcome retention, task-store drift and routing circuits fixed (NF-2026-01560, NF-2026-01561, NF-2026-01563, NF-2026-01565, NF-2026-01564, NF-2026-01559, NF-2026-01557, NF-2026-01568, NF-2026-01554).

## 0.12.56 — 2026-10-16

### Fixed

- Bundled runtime 0.12.56: `reject_review` pins the predecessor's `terminal_substatus`, so a relaunch after `validation_failed` is no longer refused as `rework_no_delta` (NF-2026-01556); `recover_blocked_rework` recovers a retained candidate across committed canonical drift while uncommitted drift still refuses (NF-2026-01558); an unreachable provider API is classified as transient (NF-2026-01470); learning commits are accepted for archived manager-accepted cards (NF-2026-01463).

## 0.12.55 — 2026-10-16

### Fixed

- Bundled runtime 0.12.55: VS Code LM (GLM) routing no longer reports a live window as `host_stale` (NF-2026-01550); OpenCode model discovery retries an empty probe (NF-2026-01551); a rework rebased onto newer canonical code keeps its inherited required outputs (NF-2026-01552); a rework that reproduces an operationally-failed predecessor is no longer refused as `rework_no_delta` (NF-2026-01555).

## 0.12.54 — 2026-10-15

### Fixed

- Bundled runtime 0.12.54: GLM (VS Code LM) workers bind semantic edits by their first and last line and never finalize mid-recovery (NF-2026-01533, NF-2026-01539); every OpenCode Go model is available and discovery survives a slow `opencode models` probe (NF-2026-01545); an OmniRoute provider declared in the v2 `providers` block works (NF-2026-01511); Source Graph `bodygrep` searches every indexed file (NF-2026-01540); manager callbacks accept the hinted ack ids and no longer flood a new session with old wakes (NF-2026-01547, NF-2026-01548); the manager edit CLI takes line anchors (NF-2026-01541).

## 0.12.53 — 2026-10-15

### Fixed

- Bundled runtime 0.12.53: semantic edit binds ranges by their first and last line and relocates shifted ranges (NF-2026-01533), refuses edge-dropping or escape-changing replacements (NF-2026-01538) and reports dropped trailing blank lines and escape drift (NF-2026-01531, NF-2026-01532); `models.json`-enabled routes such as GLM 5.3 and OmniRoute launch without a catalog row (NF-2026-01536); reviewer autolaunch no longer spins (NF-2026-01537); NeedFix card fields share one vocabulary (NF-2026-01400).

## 0.12.52 — 2026-10-15

### Fixed

- Bundled runtime 0.12.52: the Manager chat no longer fails on a cold start with `mcp_initialize_failed:mcp_request_timeout` (NF-2026-01525, NF-2026-01528); OpenCode 2.x workers on Linux find their credentials in `opencode.db` (NF-2026-01526); semantic edit refuses syntax-breaking replacements (NF-2026-01527); sandbox relay errors, validation-lane refusals and rework recovery are reported and handled correctly (NF-2026-01523, NF-2026-01529, NF-2026-01530).

## 0.12.51 — 2026-10-14

### Added

- Bundled runtime 0.12.51: AppContainer OpenCode workers reach an owner-configured loopback provider such as OmniRoute through a job-scoped port relay, with no loopback exemption (NF-2026-01503).

## 0.12.50 — 2026-10-14

### Changed

- Bundled runtime 0.12.50: every Claude CLI seat pins the 5.5 family (claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5) and the workforce catalog counts their usage; OpenCode workers receive an owner-configured custom provider such as OmniRoute; aged scratch storage is swept; task-recovery and accept-receipt fixes (NF-2026-01517, NF-2026-01522, NF-2026-01502, NF-2026-01449, NF-2026-01516, NF-2026-01518, NF-2026-01519).

## 0.12.49 — 2026-10-13

### Fixed

- Bundled runtime 0.12.49: OpenCode runs that recover from a provider error finish as review-ready; sandbox Y:/Z: drives no longer accumulate; a recovered card no longer auto-relaunches from a stale retry, and the recovery instruction reaches the worker; a reject to pending drops the stale recovery instruction; accept with a manager correction can no longer lose its workspace to retention GC (NF-2026-01493, NF-2026-01498, NF-2026-01504, NF-2026-01512, NF-2026-01513, NF-2026-01514, NF-2026-01515).

## 0.12.48 — 2026-10-13

### Fixed

- Bundled runtime 0.12.48: the CI blocker that stopped 0.12.47 from publishing is fixed (NF-2026-01492). This is the first published build with the 0.12.47 changes below.

## 0.12.47 — 2026-10-13

### Added

- Restart button on pending, blocked and processing tasks in the task detail, behind a confirmation (NF-2026-01483).
- Manager Chat: Stop button, enabled only while a turn runs (NF-2026-01479), and a Copy button on each bubble and task block (NF-2026-01478).

### Changed

- The Coordinator routing / Known repos strip is removed from the dashboard.

### Fixed

- Bundled runtime 0.12.47: reopening Manager Chat never starts turns by itself (NF-2026-01475); OpenCode worker key and model discovery (NF-2026-01474, NF-2026-01477); real worker on transient relaunch (NF-2026-01480); AppContainer Claude auth retry (NF-2026-01484); host-lane retry of validation_failed (NF-2026-01486).

## 0.12.46 — 2026-10-12

### Added

- OpenCode models in the workforce chain and the Manager Chat picker, up to 256 rows (NF-2026-01454).
- Manager Chat restores the last session on open, wires Rotate, adds Close, and pairs each tool call with its result in one row.

### Changed

- Bundled runtime 0.12.46: compact manager task/NeedFix replies by default (NF-2026-01447); Claude workers follow Claude Code's family aliases, so they run the current Claude 5.5 models.

### Fixed

- MCP preflight trusts the `initialize` server version and skips the `dashboard_health` probe on a match (NF-2026-01435).

## 0.12.45 — 2026-10-11

### Fixed

- Workers: the prompt-on-stdin guard now covers the Kilo and OpenCode CLIs too, so a lost prompt fails closed instead of launching on an empty stdin (NF-2026-01423).
- Bundled runtime 0.12.45: `opencode_go_api_key_env` auth helper and the Windows/Linux portability fix in the OpenCode launch-contract test.
- Bundled runtime: the worker supervisor persists `supervisor_error` even when the AppContainer child teardown raises out of `poll()` (NF-2026-01456), so a dying contained worker never leaves its card on a stale `running` status.

### Qualification

- Linux sandbox (Landlock+seccomp) smoke verified on WSL2; suite green on Windows and Linux.

## 0.12.44 — 2026-10-11

### Fixed

- Linux worker sandbox: the chmod no-op applies only to OpenCode workers again; Kilo/Grok and the other workers keep the 0.12.42 behaviour, which 0.12.43 had broken (NF-2026-00153).

## 0.12.43 — 2026-10-11

### Fixed

- Linux worker sandbox: chmod-family calls report success without changing the mode in worker mode, so OpenCode 2.x workers start instead of dying on `EPERM` (NF-2026-00153).

## 0.12.42 — 2026-10-11

### Fixed

- OpenCode workers on Windows reach the model turn (compat CLI winfix.5) and reach the worker MCP server through the host pipe bridge (NF-2026-01454).
- Live output keeps JSON escapes intact during redaction, so non-ASCII provider lines parse.
- Activation sets the dual-stack connect fallback at runtime (NF-154).

### Added

- Live output timeline rows for OpenCode/Kilo JSONL parts and DeepSeek/GLM VS Code LM events, with coalesced reasoning chunks and heartbeats.

### Known limitations

- Kilo cannot start inside the Windows AppContainer (Bun async `realpath` returns `EPERM`). Use Grok through OpenCode.

## 0.12.41 — 2026-10-09

### Fixed

- Bundled MCP runtime: `workforce_rank` and `environment_preflight` decide route-contract tool capabilities from one vocabulary, so a catalog spelling can no longer make rank and preflight disagree (NF-2026-00731).
- Bundled MCP runtime: `retry_finalization` re-measures a candidate in the host lane when its validations fail only because the AppContainer lane cannot execute them, instead of stranding a correct candidate (NF-2026-01030).
- Bundled MCP runtime: file enumeration honours `.gitignore`; ignored paths are excluded and dropped on refresh, while force-added tracked files stay indexed (NF-2026-01393).
- Bundled MCP runtime: a rework that reproduces a `validation_failed` predecessor byte for byte with passing validation is accepted as the recovery instead of being refused as `rework_no_delta` (NF-2026-01405).
- Bundled MCP runtime: a ctest row that found no tests is a failure, never a pass (NF-2026-01338).
- Bundled MCP runtime: mined procedure steps are cut to the registry's byte bound instead of the whole proposal being refused for one long step (NF-2026-01432).
- Bundled MCP runtime: a `template_unclassified` refusal names the closest template, the differing field and the audited escape (NF-2026-01441).
- Bundled MCP runtime: deleted lines no canonical symbol owns are reviewed under the module target in indexed files instead of raising a permanent `deleted-symbols-unresolved` unknown (NF-2026-01437).
- Bundled MCP runtime: a Claude per-response output-token cap is a transient provider failure that retries instead of blocking the card (NF-2026-01439).
- Bundled MCP runtime: a card held for a transient retry is relaunched exactly once after its `retry_not_before`, instead of waiting for a manual retry (NF-2026-01438).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.40 — 2026-10-09

### Fixed

- Bundled MCP runtime: a rework relaunch rebases onto the predecessor's recorded launch-time canonical blob, so a predecessor seeded over uncommitted canonical bytes no longer fails with a false `rework_base_drift` (NF-2026-01431).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.39 — 2026-10-09

### Added

- The Tool Recipes window lists each recipe with origin, family, version, run counts, exit distribution and last use, with a per-recipe detail view (NF-2026-01424).
- Bundled MCP runtime: accepted learning commits mine recurring validation commands into proposed tool recipes (NF-2026-01425).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.38 — 2026-10-08

### Added

- The Skills window lists each skill with its lifecycle, owner, stages, usage counts and last use (NF-2026-01399).
- Bundled MCP runtime: accepted learning commits mine and propose skills on their own (NF-2026-01412); a skill backed by two independent accepted actors activates automatically, and a registered evidence sweep backfills past commits (NF-2026-01411).

### Fixed

- Bundled MCP runtime: skill evidence reaches every traversed stage and rejected reviews no longer stamp negatives (NF-2026-01411); one over-cap skill no longer aborts the skills packet (NF-2026-01416).
- Bundled MCP runtime: Grok (Kilo) and OpenCode workers receive the prompt on stdin, so normal cards no longer fail at spawn on Windows (NF-2026-01417).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.37 — 2026-10-08

### Added

- Task live output previews vscode_lm worker text and reasoning while it runs (NF-2026-01380).
- The OpenCode manager seat runs a readable-reasoning variant, so its thinking streams into Manager Chat (NF-2026-01384).

### Fixed

- The model picked in Manager Chat becomes the manager seat identity (NF-2026-01383).
- vscode_lm forced review offers only submit; later staged ranges refund a free-phase turn (NF-2026-01388, NF-2026-01385).
- vscode_lm staged edits above the first line-count change keep their coordinates; finalize never drops a stage awaiting fresh-pair recovery and stays bounded (NF-2026-01404).
- Bundled MCP runtime: skills select on ordinary cards (NF-2026-01397), unrun validation is never a pass (NF-2026-01392), plus promotion, workspace and review-evidence fixes (NF-2026-01381, NF-2026-01390, NF-2026-01391, NF-2026-01394, NF-2026-01395, NF-2026-01401, NF-2026-01407).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.36 — 2026-10-06

### Fixed

- vscode_lm workers can make several edits in a required output again: readiness no longer finalizes the run after the first staged edit; the run ends on the worker's finalize or once it stops making progress (NF-2026-01378).
- Manager Chat Claude turns retry once without `--thinking-display` when the installed CLI rejects that option (NF-2026-01353).
- OpenCode statusless `provider.no-route` is a typed route failure (NF-2026-01374).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.35 — 2026-10-06

### Fixed

- The worker bridge derives an omitted semantic-edit apply `idempotency_key`, so a second edit on an already-staged file no longer dies `semantic_edit_apply_input_invalid` (NF-2026-01373).
- .NET worker seed restores centrally pinned transitive packages (NF-2026-01366).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.34 — 2026-10-06

### Fixed

- Picking a Manager Chat conversation or model makes it the manager seat: the pick renews the seat lease and pins the model, and the repository/coordinator lines show `manager_chat <backend>/<model>` instead of `codex` (NF-2026-01376).
- OpenCode workers get the native `mcp.servers.awh` config with `codemode: false` and run `--standalone`, so the direct `awh_*` tools are visible and seats no longer collide on port 55552.
- A refused worker semantic-edit apply names each invalid field and the valid next call (NF-2026-01373).
- vscode_lm optional creates follow the exact `required_create_paths` (NF-2026-01330).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.33 — 2026-10-06

### Fixed

- Rework overlay: an inherited `unsupported_fail_closed` file (for example `CMakeLists.txt`) is digest-only evidence instead of failing every worker Source Graph call (NF-2026-01369).
- A zero-delta rework ends `worker_failed` (`rework_no_delta`) instead of reaching review; failed live Source Graph calls void injected orientation (NF-2026-01370).
- The Release workflow waits for the exact-commit push CI run instead of rejecting a release whose CI is still running (NF-2026-01372).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.32 — 2026-10-05

### Fixed

- AppContainer .NET prerestore: `.slnx`, the canonical solution, and card-added projects via a synthetic seed (NF-2026-01366).
- A registered OpenCode executable applies to isolated worker launches instead of falling back to PATH (NF-2026-01250).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.31 — 2026-10-05

### Fixed

- C/C++ builds run inside the Windows AppContainer (derived MSVC env, VS tools on `PATH`, fresh registry `PATH`, NMake and `/Z7` defaults; ninja's pipe denial reported as a sandbox restriction) (NF-2026-01337).
- `dotnet build/test/restore/publish` in the AppContainer validation lane (NF-2026-01366).
- Bare `os.open` is binary on Windows process-wide (NF-2026-01365).
- Backend-mismatch validation failures are control-plane causes (NF-2026-01346).
- Rework overlay merges keep `.gitattributes` line endings in sparse worktrees; the POSIX spill-root fallback; Linux/macOS CI passes again.

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.30 — 2026-10-05

### Fixed

- Source Graph partitions ending in byte 0x1A are published intact on Windows, so quality reviewers no longer fail prewarm with a malformed database (NF-2026-01365).
- `bodygrep` returns first-party hits before vendored ones (NF-2026-01363).
- Refused Claude auth relaunches keep their reason; relaunch files age out with their run (NF-2026-01360).
- Worker concurrency cap in the default process list (NF-2026-01359).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.29 — 2026-10-05

### Fixed

- Quality reviewers can run in parallel again: live hub database and lock files stay out of reviewer workspaces (NF-2026-01358).
- A Claude worker relaunched after an auth refresh gets its exact prompt or fails closed (NF-2026-01354).
- Worker concurrency cap reported in bootstrap and the process list (NF-2026-01359).
- Settings: enabling a model lifts its disabled adapter gate (NF-2026-01355); KB writes on legacy knowledge bases (NF-2026-01356); stale runtime generation warning and stable `.mcp.json` launcher (NF-2026-01357).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.28 — 2026-10-05

### Fixed

- Manager Chat: Enter sends; a send during a running turn is queued ahead of the next callback; the panel follows a session rotation and the Thinking timer no longer runs on; a refused send restores the text.
- Manager Chat shows Claude's thinking; event log bounded by bytes with tail reads (NF-2026-01233); one provider error per failed turn (NF-2026-01232); first Send binds the persisted conversation (NF-2026-00989); measured-fill rotation (NF-2026-01238); partial survives a mid-turn message (NF-2026-01230).
- A Claude manager behind the `py` launcher verifies (NF-2026-01005); callback wakes no longer multiply and move to the verified manager (NF-2026-00843, NF-2026-00972, NF-2026-01095).

### Added

- Manager Chat image attachments by paste, drop or Attach (up to 4 images, 5 MiB each).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.27 — 2026-10-05

### Fixed

- `agent_retry_finalization` re-mints a drifted toolchain receipt and still refuses a forged one (NF-2026-01349).
- A scope-rejected card that retention blocked as `finalize_failed` recovers with `scope_rejection_resolved` (NF-2026-01350).
- Transient Windows read denials of attempt artifacts are retried; a bare `[Errno 13]` names its site (NF-2026-01351); rework feedback up to 8000 bytes is kept whole, longer is refused (NF-2026-01352).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.26 — 2026-10-04

### Fixed

- Shell residue (`$null`, `nul`, `*.stackdump`) no longer causes `scope_rejected`, and `agent_retry_finalization` recovers that state (NF-2026-01345).
- Dependent validation-only replays verify their toolchain receipt; receipt refusals are typed (NF-2026-01346).
- Large-predecessor reworks relaunch within the crash-retry packet cap (NF-2026-01347); transient Windows sharing denials are retried (NF-2026-01348); manager-recovered blocked cards reroute correctly (NF-2026-01344).

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.25 — 2026-10-04

### Fixed

- Windows AppContainer validation commands get the request's own temp directory instead of the adapter-shared `AC\Temp`; non-Python commands run under a trampoline that restores TEMP/TMP (NF-2026-01341).
- The recorded command stays the declared argv and exit codes are preserved. Includes the 0.12.24 same-range editor-correction recovery.

### Qualification

- Independent component regressions and an opt-in live AppContainer probe pass; installation, activation and live qualification are separate evidence.

## 0.12.23 — 2026-10-03

### Fixed

- Windows Source Graph writer contention uses a verified process-creation identity through the platform interface; PID-only or unknown identity stays fenced.
- Foreign-process signalling, private ownership, atomic publication and existing safety gates are unchanged.
- Canonical OpenCode executable binding and AST closure caching are included. Full sandboxed Muse/MCP startup and Manager Chat end-to-end qualification remain unclaimed.

### Qualification

- Independent component regressions pass; installation, activation and live qualification are separate evidence.

## 0.12.22 — 2026-10-03

### Fixed

- Explicitly allowed optional outputs are accepted by editor-worker staging, with unchanged scope/action, semantic hash/range, content-fidelity and mandatory-completion checks.

### Qualification

- Old-source red/new-source green production collector/text-transport regression, independent bridge/console harnesses and Python checks pass.
- Installation and live worker replay remain separate checks. Full Manager Chat, sandboxed OpenCode/Muse, context-policy and Skills completion are not claimed.

## 0.12.21 — 2026-10-03

### Fixed

- Authorized complete-create worker stages use a separate 255 KiB bound; general, range-edit, malformed and unauthorized requests keep 16 KiB.
- Scope, payload fidelity and mandatory-output checks remain intact. Oversize diagnostics report the actual bound.

### Qualification

- Independent Node bridge and 100 Python regressions passed. Packaging and live activation remain separate checks.
- Full Manager Chat, shared all-seat context policy, sandboxed OpenCode/Muse and Skills completion are not claimed.

## 0.12.20 — 2026-10-03

### Fixed

- Editor workers use a dedicated write-only MCP child instead of the read-only dashboard child, with one Source Graph/prepare/apply session and unchanged server claim/scope/HMAC authorization.
- Worker launch stays disabled; Manager/dashboard close no longer loses worker targets. Repository switch and deactivation dispose the worker connection.

### Qualification

- Independent full extension qualification passed across 64 test files, plus 16 Python worker authorization regressions. Packaging, installation and genuine live edit proof remain pending.
- Full Manager Chat, sandboxed OpenCode/Muse and Skills coverage are not claimed.

## 0.12.19 — 2026-10-03

### Fixed

- Windows worker validation prefers repository-local temporary storage over inherited host temporary paths.
- Language-model workers continue on verified Source Graph progress without relaxing duplicate or no-progress safeguards.
- Zero-diff disposition fixtures support Git long paths and owned cleanup of read-only Git objects.

### Qualification

- Restoration candidate only: focused independent checks passed; full final Python qualification remains pending after a previous run reported 35 failures. Installation and live activation are not yet verified.
- Manager Chat completion, sandboxed OpenCode/Muse startup and Skills invocation coverage are not claimed.

## 0.12.18 — 2026-10-03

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

## 0.12.17 — 2026-10-03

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

## 0.12.16 — 2026-10-02

### Fixed

- Source Graph recovery rolls a hot journal back on a private staged copy and publishes it through the staged-generation path instead of opening the canonical index writable. A reader holding the index no longer turns recovery into a 33 s raw `database is locked` under the writer lease: contention is a typed, retryable standby (`publish:sqlite_busy`, or `connect:snapshot_changed` when another opener rolled the index back between the two copies) reported in about a second (NF-2026-01186).
- A failed `vscode_lm` tool turn reports its real reason instead of `mcp_unavailable`, and the sanitized message still never carries raw child output, environment values or filesystem paths (NF-2026-01201).
- Only consecutive malformed `vscode_lm` replies exhaust the invalid-JSON budget: the counter resets after every parsed envelope (NF-2026-01200).

## 0.12.15 — 2026-10-02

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

## 0.12.14 — 2026-10-01

### Added

- Validation evidence and the review packet carry pytest outcome counts and the first failure block for each pytest validation row, and the packet reports `validation_skipped_total`, so a reviewer sees what a command measured instead of only its exit code (NF-2026-01155).

### Fixed

- A rework launch whose predecessor paths were cleanly rebased onto a drifted main no longer fails with `rework_overlay_hash_mismatch`: the overlay seals the rebased bytes when they match the post-seed workspace baseline, and foreign bytes are still refused (NF-2026-01187).
- Windows child termination is a bounded ladder that ends in the kill-on-close Job and never reports a live child as stopped (NF-2026-01166).
- The VSIX packaging test fixture builds into the validation scratch root and leaves the release `dist` untouched (NF-2026-01183).
- A Codex manager that switched to another repository can switch back: the shared-route identity takes the owner window from a coherent ownership-ledger projection, so the reverse transfer no longer fails with `route_ownership_epoch_conflict` (NF-2026-01188).

## 0.12.13 — 2026-10-01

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

## 0.12.12 — 2026-10-01

### Fixed

- The NeedFix header card reports the store's real active and stored counts instead of the length of the 200-row snapshot page; a new additive `stored` field feeds the "stored" label, and `truncated` means only that the items page is bounded (NF-2026-01171).
- A terminal launch failure that changed nothing is recoverable on a clean root: `recover_blocked_rework` proves the request's own worktree untouched against its workspace baseline, refuses untracked files the baseline does not cover, and re-checks a stat fingerprint of the tree under the writer lease without spawning (NF-2026-01160).

## 0.12.11 — 2026-10-01

### Added

- `reject_review` and `recover_blocked_rework` accept an optional `validation_amendment`: validated commands are appended to the card's validation in the same transaction, so a reject reason that demands new evidence is runnable by the next attempt's terminal validation; an over-cap amendment is refused on every branch, including an idempotent replay (NF-2026-01151).

### Changed

- The C/C++ quoted-include seeding moved into `worker_workspace_include_seed.py`, so `worker_workspace.py` is back under the module-size ratchet without raising the limit (NF-2026-01156).

## 0.12.10 — 2026-10-01

### Added

- Converted NeedFix rows get SZZ-style escaped-defect attribution: the lines a fix deleted or modified are blamed back to the accepted card whose sealed receipt promoted them, and tied, mixed or ambiguous blame stays `unknown`; `scripts/needfix_attribution_backfill.py` backfills existing rows (dry-run by default) (RM-2026-00076).

### Fixed

- Concurrent reviewer launches on Windows share one AppContainer profile: `derive_identity` retries a raced `CreateAppContainerProfile` (bounded, with jitter) and falls back to deriving the winner's SID (NF-2026-01096).
- Tests inside the worker sandbox run for real: the symlink capability guard raises an `OSError` instead of `pytest.skip`, so `tmp_path` tests no longer skip silently, and only a real symlink denial is reported as `sandbox_capability_denied:symlink` (NF-2026-01150, NF-2026-01163).
- A read-only worker seat degrades an oversized Context MCP reply to truncated inline content with a typed `spill_unavailable` instead of failing the query; collision and tamper failures stay fail-closed (NF-2026-01162).
- A review lens whose only reviewer hit a process limit gets a fresh reviewer instead of reusing the blind one, and `accept_preview` predicts `reviewer_could_not_inspect:<lens>` with the same classifier `accept_review` uses (NF-2026-01158).
- KB and AI Memory writes fill `created_at`/`updated_at` on legacy schemas with NOT NULL timestamp columns instead of failing the insert; upserts keep `created_at` and refresh `updated_at` (NF-2026-01161).

## 0.12.9 — 2026-09-30

### Fixed

- Code tasks on C/C++ repositories seed the project headers named by angle-bracket `#include <x.h>` directives, resolved against the declared include roots only (NF-2026-01149).
- A Claude CLI launch on the haiku route passes the Claude Code model spelling `claude-haiku-4-5` on `--model`, so it no longer fails with `model_not_found`; every other subsystem keeps the canonical `claude-haiku-4.5` id (AIWORKHUB_01182).
- OpenCode workers can no longer reach the write/patch/multiedit/todo/list builtins, and the `opencode/*-free` route is reported as `opencode_free_tier_client_restricted` instead of disappearing from discovery (NF-2026-01081).
- Rejecting a review also cancels the live auto quality reviewers bound to the rejected request (NF-2026-01087).
- Tests that need symlinks or named pipes carry `requires_symlink` / `requires_named_pipe` markers and skip with `sandbox_capability_denied:<capability>` only where the worker sandbox denies that capability (NF-2026-01138).
- The header manager-chat insight card and its dead dialog path are removed; the sidebar control is the single entry point (AIWORKHUB_01180).

## 0.12.8 — 2026-09-30

### Fixed

- A running reviewer stays visible to lens exclusivity and reuse for its whole life, not only the spawn window (NF-2026-01131).
- A rework launch seeds from the recorded, digest-bound delta artifact first; an emptied predecessor worktree no longer blocks it (NF-2026-01044).
- A supervisor spawn failure reaches the terminal event as the transient `sandbox_spawn_failed` (NF-2026-01136).
- A ranged `read_first` entry (`path:N-M`) no longer fails launch as an unknown path (NF-2026-01137).
- A route whose every recent launch died in the sandbox is marked not launchable, so auto reviewer routing stops picking it (NF-2026-01140).
- Write-path normalization keeps the dot in `.aiworkhub/...` paths, and `reject_review` refuses residual paths that are unsafe or outside `allowed_writes` (NF-2026-00535).
- The forbidden-vs-`allowed_writes` guard no longer fails open on a `.//` or leading-`/` spelling, and a file-valued `allowed_writes` entry no longer covers nested paths (NF-2026-01144).

## 0.12.7 — 2026-09-30

### Fixed

- The SDLC sync opens no case for quality-reviewer cards or for withdrawn tasks that were never accepted, and reports them as skipped (NF-2026-01133).
- Escaped-defect attribution counts only converted NeedFixes and trusts the store-verified `caused_by` regardless of the event window (NF-2026-01134).
- The test stage falls back to the historical accepted-outcome authority when only the live promoted bytes changed since accept (NF-2026-01132).
- A card that task hygiene archives after it was accepted is no longer treated as withdrawn, so its build, test and deploy proofs verify (NF-2026-01135).

## 0.12.6 — 2026-09-29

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

## 0.12.5 — 2026-09-29

### Added

- SDLC control bands: a deterministic detector compares the last 20 decided cards with the 100 before them (first-pass acceptance, review rounds, validation-failed rate) and files a medium NeedFix at 2σ and a high one at 3σ, one per metric, with no model in the loop (RM-2026-00076).
- Escaped-defect attribution: a NeedFix whose fix card was accepted is traced by blame to the accepted card that introduced the defect and linked through a validated, immutable `caused_by` (RM-2026-00076).
- Release receipts: `scripts/release_receipt.py` records each built VSIX (commit, digest, rollback target) and its installed confirmation in the tracked `.aiworkhub/releases.jsonl` (RM-2026-00076).

### Fixed

- A worker contained in an AppContainer can run its card validation in-loop: `validation_run` executes in a separate validation AppContainer instead of refusing, so workers no longer loop blind until post-exit validation (NF-2026-01120).
- The reconciler heartbeat no longer reads as stale: its status temp file is hardened to an owner-only DACL when the inherited one is untrusted, so the durable status is written (NF-2026-01119).

## 0.12.4 — 2026-09-29

### Added

- Automatic cleanup janitor: every done, reject or archive decision queues one per-repository sweep on a background thread. The sweep removes finalized worker worktrees (sealing each rework predecessor's delta first), unreferenced rework deltas, decided attempts' terminal logs, aged process bundles and expired spill payloads. It retires callbacks of decided tasks, archives decided tasks past their TTL, and closes NeedFix whose linked task was accepted. Hints coalesce, and the sweep wakes itself at the next restore deadline.
- `aiworkhub_task_create` takes a declared difficulty (bounded / standard / complex), and the worker's reasoning effort follows it instead of always running at maximum (NF-2026-01101).

### Changed

- The janitor is the single deletion path: the separate accepted-artifact cleanup lane is retired. A step that fails, or an item it cannot delete, makes the sweep report `ok: false` and files one deduplicated NeedFix instead of failing silently.
- A reviewer packet now carries what the reviewer used to fetch turn by turn, so a review is one bounded read pass (NF-2026-01108).

### Fixed

- The automatic review chain reuses a usable or running reviewer for the same target, claim epoch and lens instead of launching a duplicate (NF-2026-01064).
- The retention test fixtures no longer need local git transport, so validation runs inside the worker sandbox (NF-2026-01116).

## 0.12.3 — 2026-09-28

### Changed

- A rework round is reviewed on the hunks that changed since the predecessor round: the candidate carries a sealed rework delta, and a lens that already judged the predecessor reviews only those hunks instead of the whole candidate. An unreadable or partial delta falls back to the full review surface with a recorded reason (NF-2026-01093).

### Fixed

- The manager's rework amendment is sealed into every reviewer lens packet, so the reviewer judges the candidate against the amended contract instead of the original card (NF-2026-01086).

## 0.12.2 — 2026-09-28

### Fixed

- Manager AI Memory search and writes repair a missing `memories_fts` index in place without losing rows, so a legacy or half-migrated store no longer fails the worker's mandatory AI Memory call with `fts_unavailable` (NF-2026-01083).
- A stale Manager Console session no longer holds the manager seat: bootstrap reports the calling chat's own route, task creation stops stamping the expired session as callback origin, and wake never starts on it (NF-2026-01078).
- Semantic edit numbers lines on `\n` only, so a range from Source Graph, git or an editor selects the same text in files holding bare CR, U+0085 or U+2028; a junction path component is refused like a symlink (NF-2026-01077).
- A reviewer spends a submit attempt only on its own rejected submission, never on a supervisor persistence fault (NF-2026-01074).
- Source Graph directory diff reports edits that differ only in invalid UTF-8 bytes as binary and names the correct side of a skipped file (NF-2026-01079, NF-2026-01085).
- The runtime symlink escape test skips only when the symlink privilege is missing, so the AppContainer validation lane no longer fails it (NF-2026-01071).

## 0.12.1 — 2026-09-28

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

## 0.12.0 — 2026-09-27

### Fixed

- The Windows AppContainer git helper temp directory no longer uses 8.3-shaped path components, so in-container `git init` stops failing with rc=128 on the traverse-only sandbox root (NF-2026-01053).

## 0.11.99 — 2026-09-27

### Fixed

- Reading NeedFix reconciles explicit `Resolves: NF-YYYY-NNNNN` trailers on HEAD-reachable commits into verified resolution, so hand-integrated fixes close without manual transitions; a git timeout falls back to a bounded newest window and a held database write keeps the watermark for the next read (NF-2026-01048).
- Linking a NeedFix to an existing task with a verified integrated commit resolves it and reports `resolved: true` on the first link; active NeedFix state is derived from the linked card (NF-2026-01048, NF-2026-01049).
- Source Graph `bodygrep` searches the inner text of a quoted phrase instead of falling back to a token scan (NF-2026-01051).

### Performance

- The declared-invariants gate parses each module once and shares one scan per check, cutting a card validation from about 111 s to about 33 s (NF-2026-01052).

## 0.11.98 — 2026-09-27

### Fixed

- Contained Claude workers on Windows get the PowerShell tool instead of a Git Bash that cannot start inside the AppContainer; every Bash deny has a PowerShell mirror and recursive PowerShell discovery stays denied (NF-2026-01043, NF-2026-01046).
- Contained validation reads a host-owned tree-sitter grammar mirror under `.aiworkhub/runtime/tree-sitter-cache` instead of the per-user cache on C:, with a read-only grant scoped to that mirror (NF-2026-01042).

## 0.11.97 — 2026-09-27

### Fixed

- A VS Code LM credit-limit refusal opens that route's circuit until its reset, so unpinned launches stop re-picking an exhausted route (NF-2026-01036).
- Accept review's seam guard is green again: `_accept_manager_identity` is declared as an accept-review local name.
- A template card created with a validation override keeps the repository package gate (NF-2026-01041).
- Provider-output failure classifiers move out of `process_launcher` into their own module; the module size ratchet is back to 14148 (NF-2026-01041).
- Test suites follow their contracts: AppContainer sandbox-root grants (NF-2026-01039), the paged review packet, the codex stdin prompt, and LSP symlink tests that skip only when the symlink privilege is missing (NF-2026-01042).

## 0.11.96 — 2026-09-27

### Fixed

- The Windows AppContainer validation lane keeps `git` on `PATH`; only the interactive agent lane drops Git Bash, so candidate tests that spawn `git` stop failing in-container (NF-2026-01037).
- A NeedFix can link a superseded card when its fix is a commit verified on `HEAD` (`integrated_commit`), closing NeedFixes whose fix was integrated by hand (NF-2026-01030).
- Accept evidence `verified_by` names the resolved manager instead of a hardcoded provider (NF-2026-01038).
- Sparse worker checkouts follow `importlib` dynamic imports and module-file siblings (NF-2026-01024).
- Supersede/archive receipts are bounded, the quality-review packet is paged under the host inline limit, semantic edit refuses drive-qualified and UNC paths, and policy files are pinned to LF so autocrlf worktrees stay byte-exact (NF-2026-01028/01029/01033/01034).

## 0.11.95 — 2026-09-27

### Fixed

- Upgrade garbage collection accepts worker workspaces left under the pre-0.11.94 repository-namespaced `%TEMP%` root, so rework relaunches and the legacy drain are no longer refused with `gc_workspace_shape_mismatch`.
- Source Graph repairs a damaged full-text index in place instead of staying stale.
- Terminal failures keep their measured launcher and sandbox classes instead of collapsing into `runtime_error`.
- OpenCode configuration, TOML quoting and protocol line coercion each have one owner again, clearing the copied-helper drift on main.

## 0.11.94 — 2026-09-27

### Fixed

- Windows AppContainer worker sandboxes live inside the repository under `.aiworkhub/runtime/worktrees` and are reached through a per-logon drive letter; a launch no longer writes permissions on the user profile or `%TEMP%`.

## 0.11.93 — 2026-09-27

### Fixed

- Windows AppContainer workers start and finish without walking the whole user profile: parent-folder traverse permissions are written to one folder only.

## 0.11.92 — 2026-09-26

### Fixed

- Manager route details show the active Manager Chat session, model and backend.

## 0.11.91 — 2026-09-26

### Fixed

- Callbacks are sent to both the existing Codex or Claude thread and the active Manager Chat session.

## 0.11.90 — 2026-09-26

### Added

- Manager chat shows thinking and tool calls during the turn. A Reasoning depth control sets Claude and Codex effort.

## 0.11.89 — 2026-09-26

### Fixed

- Manager Chat can create a callback task against its active session without a Codex thread UUID.

## 0.11.88 — 2026-09-26

### Fixed

- An OpenCode model switch stays on. A stale settings refresh no longer redraws the toggles.

## 0.11.87 — 2026-09-26

### Fixed

- Choosing a model sends that model's CLI, not the hidden default. The chat stays empty until you continue a saved session or send.

## 0.11.86 — 2026-09-26

### Changed

- The provider combo is gone. Pick a model; that session binds to the CLI that runs it.

## 0.11.85 — 2026-09-26

### Fixed

- The provider and model combos keep the click. A status refresh no longer snaps them back to the session's last route.

## 0.11.84 — 2026-09-26

### Changed

- A manager session is the owner's conversation. The session list is not split by provider, and the selected model rebinds that same session.

## 0.11.83 — 2026-09-26

### Changed

- Manager chat no longer repeats the dashboard task list. The session list follows the selected backend, and Delete removes a session you do not want to keep.

## 0.11.82 — 2026-09-26

### Added

- Manager chat loads the last session, opens the first session on the selected model, and renames the active session. Callbacks follow that session, and its turns are written to Context Graph.

## 0.11.81 — 2026-09-26

### Fixed

- Source Graph binds dotted Python imports and same-file or imported annotations. Bare stdlib names stay unbound.

## 0.11.80 — 2026-09-26

### Fixed

- Source Graph no longer treats document.createElement as a local helper, and it binds an exact MCP tool call to its Python handler.

## 0.11.79 — 2026-09-26

### Fixed

- Source Graph health flags a missing Python/JavaScript call boundary instead of staying silent.

## 0.11.78 — 2026-09-26

### Fixed

- Source Graph overlays stay open when a cross-device hardlink fails.
- AppContainer workers use PowerShell instead of Git bash.

## 0.11.77 — 2026-09-26

### Fixed

- VS Code LM staging accepts string line numbers and `action`/`path` aliases. A one-line edit is no longer rejected as `range_invalid` before the worker sees it.

## 0.11.76 — 2026-09-26

### Fixed

- Manager Chat is a persistent sidebar beside the dashboard.
- Semantic edit accepts a one-line range and a string line number.
- Windows validation-only replay uses the configured temp worktree.
- AppContainer launch no longer writes a DACL on C:\Users.
- Recovered cards can be rerouted without a review-rejection receipt.
- Truncated Source Graph bodygrep resumes from the returned cursor.
- Impact no longer drops a symbol's recorded callers when the file sample is full.
- Python crashes findings with zero precision stay advisory.
- A too-long validation temp is rebound so the nested LSP helper cwd can start.

## 0.11.75 — 2026-09-26

### Fixed

- VS Code LM workers stop after six Source Graph queries without an edit,
  instead of varying the query until the turn limit.

## 0.11.74 — 2026-09-25

### Fixed

- VS Code LM workers fail closed on repeated line-1 edit pins and invalid JSON
  instead of looping until the agent turn limit. Worker semantic edit stays on
  the worker editor.

## 0.11.73 — 2026-09-25

### Fixed

- `node` and `node --test` validations run inside the Windows AppContainer
  instead of hanging on child-process pipes or failing on protected ancestors.

## 0.11.72 — 2026-09-25

### Fixed

- Bundled Kilo/Grok workers receive a safe request-local XDG state directory.
- Windows AppContainer traversal grants stop at trusted user Temp and reject
  protected-root or pre-creation reparse-point escapes.

## 0.11.71 — 2026-09-24

### Fixed

- Editor-hosted workers stop repeated unchanged Source Graph loops before the
  broad agent-turn limit while preserving legitimate boundary changes.

## 0.11.70 — 2026-09-24

### Fixed

- Native OpenCode 2 workers route Bun temporary files to the request-local
  AppContainer temp directory instead of the package-private temp fallback.
- The Python runtime satisfies the existing module-size ratchet again.

## 0.11.69 — 2026-09-24

### Added

- Manager Chat chooses an allowed configured route and starts on first send.
- The bundled runtime includes the accepted LSP-backed Source Graph and focused
  delta-review paths.

### Fixed

- Windows AppContainer launch provisions Kilo's request-local XDG state leaf.
- Development Rules labels context-matching rules as applicable, not resolved.

## 0.11.68 — 2026-09-23

### Fixed

- Bundled runtime: C/C++ cards are no longer refused over quoted includes the
  seeding preflight cannot place.

## 0.11.67 — 2026-09-23

### Fixed

- Manager panel: Codex sessions start with the discovered models and keep
  their conversation across messages.

## 0.11.66 — 2026-09-23

### Changed

- Manager panel and model catalog: Codex and Claude model lists are
  discovered from the CLIs themselves and show model versions.

## 0.11.65 — 2026-09-23

### Fixed

- Manager panel: the Claude session can call the AIWorkHub manager tools, and
  a message is no longer shown twice in the transcript.

## 0.11.64 — 2026-09-23

### Added

- Manager panel: the model list fills itself from the enabled models of the
  chosen backend.

### Fixed

- Manager panel: the loop's writes no longer fail with `write_gate_closed`;
  it runs in its own gated MCP child started by Start and stopped by Close.

## 0.11.63 — 2026-09-23

### Added

- Dashboard: a Manager chat panel. Start a manager session on claude_cli,
  codex_cli or opencode_cli, talk to it, and watch its replies, tool calls
  and automatic callback wake-ups stream in.
- Bundled runtime: task callbacks wake an active manager session by
  themselves; Claude Code usage appears in the cost ledger; manager tools
  return compact summaries by default.

### Fixed

- Bundled runtime: validation-only replay, Windows LSP enrichment and GLM
  reviewer prose replies no longer block the task system.

## 0.11.62 — 2026-09-23

### Fixed

- Bundled runtime, Windows: rework launches no longer die before the model
  runs. The worker prompt now reaches `claude_cli` and `codex_cli` through
  stdin instead of the command line, which `CreateProcessW` caps at 32767
  characters (NF-2026-00042).

## 0.11.61 — 2026-09-23

### Added

- Bundled runtime: a host-side launch plan for the manager seat, so the
  manager CLI backend can run a turn on Windows. Workers stay confined.

### Fixed

- Bundled runtime, Windows: an AppContainer launch failure names its Win32
  cause, the executable and the command-line and environment sizes, never their
  values; an over-long command line is refused by name.
- Bundled runtime, Windows: the validation lane skips the seven host-privileged
  AppContainer tests with a named reason instead of failing every card that runs
  them.
- Bundled runtime: Source Graph no longer indexes nested linked git worktrees.

## 0.11.60 — 2026-09-22

### Added

- Bundled runtime: the provider-neutral core of the AIWorkHub manager agent
  loop. A manager session is persisted with a bounded event log, rehydrated
  from a bounded brief (handoff, open cards, state, context, role rules), and
  rotated with a handoff the next session starts from, so the managing model
  can be changed without losing state. The chat panel and the server surface
  that use it are the next releases.

### Fixed

- A validation-only replay grant is honoured from any verified manager route,
  not only `codex`, so a Claude manager can recover a blocked card.

### Changed

- The shared development assets — roadmap, NeedFix backlog, tool recipes,
  skills, KB, AI memory and the repository config — now travel with a clone.

## 0.11.59 — 2026-09-22

### Fixed

- Bundled runtime, Windows: native `claude_cli` workers now run inside their
  repo-scoped AppContainer with their worker tools (NF-2026-00025,
  NF-2026-00033, NF-2026-00034).
  - The container SID is granted only the provider install (read) and the
    per-request worktree, home and temp (modify, revoked on close).
  - Worker launches get outbound internet only. Validation launches get no
    network.
  - The worker MCP server runs on the host, behind a per-request pipe. It
    trusts no file, path or import root that the container can write.
- Bundled runtime, Windows: AppContainer validation runs pytest and ruff inside
  the container. `git diff --check` runs on the host, hardened, with a guard
  that refuses any junction, symlink or hard link in the candidate worktree
  (NF-2026-00040).
- Dashboard:
  - The header strip is compact, with uniform tiles and clamped captions.
  - Each tile shows a status dot.
  - Only attention counters (Blocked, Review, Stale) are coloured.
  - Light-theme contrast now meets WCAG AA.
  - Rows show the task title rather than worker boilerplate.
- Bundled runtime: semantic edits cannot be redirected through a planted
  junction. C/C++ `include/` headers resolve, and `cmake`/`ctest` are trusted.
  Blocked-card rework recovery works on Windows (NF-2026-00031).
- Bundled runtime: reviewer prewarm can no longer wedge the launch queue
  (NF-2026-00027). Dispatcher health reports undelivered manager-inbox callbacks
  (NF-2026-00029).
- VS Code LM bridge:
  - Declared writable files stay readable during forced staging
    (NF-2026-00023).
  - A tool name that is not allowlisted gets one correction instead of failing
    the request (NF-2026-00032).

### Known issues

- Python in an admin-owned directory outside Program Files, such as
  `C:\Python312`, needs a one-time elevated
  `icacls "<python dir>" /grant "*S-1-15-2-1:(OI)(CI)(RX)" /T`. The launch error
  names it. Per-user, Program Files and Store installs need nothing.
- Only `claude_cli` is bridged so far. OpenCode, Codex and the Copilot CLIs are
  not.

## 0.11.58 — 2026-09-21

### Changed

- Bundled runtime: an SDLC case stage can no longer be recorded `ready` on a
  caller's say-so (NF-2026-00945). `ready` for Plan, Design, Build and Test is
  accepted only when the runtime proves it, read-only and bounded, from the
  repository's own canonical receipts (the bound task and its falsifiable
  contract, a `review_ready` candidate sealed by the current claim against that
  contract, the sealed validation evidence, and the coordinator's
  accepted-outcome receipt for that candidate), and the resolved evidence is
  stored with the stage receipt. The payload supplies only the Plan and Design
  content and, for Build and Test, exact `task_id`, `request_id` and
  `claim_epoch` pointers; verdict-shaped keys such as `passed`, `verdict` or
  `sha256` are refused, and whatever cannot be proven is refused with a typed
  `stage_evidence_refused:<stage>:<code>` reason and a next action.
- Bundled runtime: a recorded `ready` receipt is re-proven on every read. A
  receipt written before this gate, one whose stored evidence no longer hashes
  or re-derives, and one whose predecessor stage is no longer proven stay
  visible for audit but read as `unknown` with a reason. A case's `cycle` is
  `complete` only when all six stages are proven now.
- Bundled runtime: Deploy and Maintain remain explicit refusals rather than
  evidence gates. The SDLC Deploy and Maintain gates do not yet consume
  canonical deploy target allowlist, release/build provenance receipt, install
  receipt, rollback receipt, deploy approval policy, deployed release identity,
  observed outcome metrics or control-limit policy, so `ready` for either stage
  is refused with each missing producer named and is never inferred, and a
  case's `cycle` cannot report `complete`. `not_applicable` is refused the same
  way until a canonical policy registry exists.

### Fixed

- Bundled runtime: the isolated launch now puts the OpenCode worker's
  request-local `awh` MCP config into the worker's own process environment
  (NF-2026-00919). It is derived from the worker MCP runtime already generated
  for the request, spelled for the selected sandbox (mount aliases under
  bubblewrap, real host paths under Landlock and Windows AppContainer), and set
  as `OPENCODE_CONFIG_CONTENT` with project-level OpenCode config disabled;
  nothing is written to disk and no global OpenCode config is touched. The
  contract fails closed: a config that does not meet it refuses the launch
  before any supervisor or worker process spawns and records the launch failure
  with a typed `opencode_worker_mcp_config_<cause>` reason, an infrastructure
  fault rather than a model-quality failure. The config must be exactly the
  `awh` server plus the worker permission contract (deny by default, only the
  `awh` worker tools allowed); its `environment` may carry only the request's
  own binding variables, never a provider credential or another inherited
  variable; it is bounded to 16 KiB of ASCII JSON; and the generated source it
  is read from must be a regular, non-symlinked, current-user-owned file beneath
  the request HOME whose request, repository and audit paths match the launch.
  This is launch wiring only: whether a live OpenCode/Muse worker then connects
  to `awh` is not measured in this release (below).

### Not in this release

- Live OpenCode/Muse worker qualification and Windows runtime qualification.
  The launch wiring is covered by unit and integration tests that run the real
  launcher with the task store, git and the supervisor spawn replaced by
  stand-ins; the Windows AppContainer cases fake the host platform, the Win32
  probe and the Win32 API. No live OpenCode/Muse worker was run against the
  delivered config and nothing was run on a real Windows host, so both remain
  unmeasured.
- Evidence gates for Deploy and Maintain: the SDLC gates do not yet consume the
  canonical deploy, release and outcome proof those stages would need, so only
  the first four SDLC stages are gated.
- LSP index integration, the OpenCode manager callback, the full stage-gated
  Playbook lifecycle, and portable `.aiworkhub` data are pending and not shipped
  here. No reasoning-quality improvement is claimed: causal reasoning-quality
  measurement remains incomplete, and inferred successor progression is still
  pending.

## 0.11.57 — 2026-09-21

### Fixed

- Bundled runtime: a reviewer or rework Source Graph overlay partition now pins
  the exact base index generation it was built against (NF-2026-00946). The
  canonical base is published by atomic replacement, so a marker that named
  only the canonical path let every ordinary publication break every in-flight
  reviewer/rework overlay. The marker now records the base generation's device,
  inode, size and `mtime_ns` and pins that generation by hard link beside the
  partition (never a copy or a content hash); reads compose with the pinned
  generation and verify its identity, so a newer canonical generation never
  leaks into a sealed review and a replaced or mutated pin fails closed. Where
  hard links are unsupported the marker records that, and a later base shift
  fails with an explicit `composed_base_shifted_unpinned` reason.
- Bundled runtime: a manager can reroute a retained candidate after a
  zero-delta launch failure that `recover_blocked_rework` already moved back to
  pending (NF-2026-00778), e.g. a claim that failed on provider authentication
  before any model work. Authority is the newest task-bound canonical
  `claim_start -> launch_failed -> blocked_rework_recovery` chain matched against
  the card's recovery and retained-predecessor identity, plus the process ledger
  proving zero changed paths on this runner; card fields alone are never
  authority, and the authorization is one-shot.

### Not in this release

- LSP index integration, OpenCode manager callback and OpenCode/Muse worker
  qualification, the full stage-gated Playbook lifecycle, and portable
  `.aiworkhub` data are pending and not shipped here. No reasoning-quality
  improvement is claimed: causal reasoning-quality measurement remains
  incomplete, and inferred successor progression is still pending.

## 0.11.56 — 2026-09-21

### Changed

- Bundled runtime: the sealed-delta verifier that rework materialization already
  used is now the write-free `verify_rework_delta_artifact`, which authenticates
  a sealed delta and returns its exact plan; `materialize_rework_delta_artifact`
  delegates to it. Recovery therefore authenticates a collected candidate with
  the same verifier a successor materializes through.

### Fixed

- Bundled runtime: explicit manager recovery of a blocked task
  (`recover_blocked_rework`) can now recover a timed-out candidate whose
  worktree retention already collected, from the delta sealed when the attempt
  terminated (NF-2026-00594). Only a truly absent worktree lets that delta stand
  in for it, and only when its descriptor binds this exact repository, task,
  request and claim epoch to an intact, non-symlinked artifact directly beneath
  the runtime's `rework_deltas` directory whose packet holds exactly the
  terminal's hash-pinned changed paths. Recovery then pins the descriptor on the
  successor's rework predecessor, so the existing materializer restores the
  sealed bytes instead of regenerating them. A present, dangling, symlinked or
  foreign worktree path keeps every retained-worktree check; a tampered,
  missing, foreign or mismatched delta fails closed with a typed
  `retained_terminal_candidate_*` reason and leaves the task unchanged; and the
  clean-root escape refuses (`clean_root_rework_sealed_delta_available`) rather
  than discard authenticated sealed bytes.

### Not in this release

- LSP index integration, the OpenCode manager callback, provider-neutral
  completion of the stage-gated Playbook, Muse worker qualification, and
  portable `.aiworkhub` data are pending and not shipped here. Inferred
  successor progression and causal reasoning-quality measurement also remain
  incomplete.

## 0.11.55 — 2026-09-21

### Added

- Bundled runtime: Roadmap list and detail views carry a server-side
  `current_wave` projection: the one in-progress wave with declared goals and
  the highest target version, with each goal checked only when all of its exact
  tasks are finished. Truncated, ambiguous, unversioned, goal-less or malformed
  Roadmap evidence yields a typed `UNKNOWN` with its reason instead of a guess,
  and a wave whose target the installed version has passed while goals are
  still unchecked is flagged overdue.
- Bundled runtime: `aiworkhub_task_create` and
  `aiworkhub_task_create_from_template` accept an optional exact
  `wave_goal_binding` (`roadmap_id`, `goal_id`, `predecessor_task_id`) that
  makes the new card that goal's current task in place of its predecessor. The
  binding is stored on the card, refused up front when it cannot apply, applied
  to the Roadmap once, and repaired by the reconciler when writes are enabled
  and the Roadmap write was interrupted. It is never inferred from a title,
  topic, version suffix or prose.
- Bundled runtime: the reconciler completes an in-progress wave only when every
  numbered acceptance criterion is mapped to a goal and every exact current
  task of every goal is canonically accepted with its own verifier receipt.
  Pending work leaves the wave in progress; missing, archived, blocked,
  superseded or unverified evidence yields a typed `unknown`. The single
  transition is write-gated, refused if the wave's goals or criteria changed
  after the verdict, records the accepted receipts, and never reads an
  installed or released version.

### Changed

- The wave mini-roadmap popup takes its wave, target and per-goal verdict from
  the bundled runtime's `current_wave` projection instead of ranking Roadmap
  rows itself. It shows the installed version and the wave's target separately
  (marking a passed target overdue), never checks a goal the runtime did not,
  and never counts an archived or stale task row as completion.

### Fixed

- Bundled runtime: worker validation sandboxes now seed a repository file that
  a declared pytest module locates by a literal `Path(__file__)`-relative path
  without importing it, plus a JavaScript asset's tracked local `require`
  targets, so such a test no longer fails on a missing asset in a sparse
  worktree (NF-2026-00551). Only git-tracked, non-dot-prefixed files inside the
  repository are seeded, as validation support rather than allowed writes:
  private state and untracked files stay out, a path that escapes the
  repository or crosses a link fails closed, and paths no filesystem can hold
  are declined instead of raising an untyped OS error.

### Not in this release

- Inferred successor progression (a successor takes a predecessor's place in a
  wave goal only through an exact binding that a task declares), the full
  stage-gated Playbook, LSP index integration, causal reasoning-quality
  measurement, and Muse/OpenCode worker qualification remain incomplete.

## 0.11.54 — 2026-09-21

### Fixed

- The bundled Source Graph reader stays in standby when another authenticated
  MCP process owns the index build; a fresh canonical index no longer appears
  degraded solely from normal builder contention (NF-2026-00933).

### Not in this release

- Automatic mini-roadmap progression, full Playbook stage gates, LSP index
  integration, causal reasoning-quality measurement, and Muse/OpenCode worker
  qualification remain incomplete.

## 0.11.53 — 2026-09-21

### Added

- Bundled worker-attempt receipts persist the selected reasoning option and
  reported model context capacity, without claiming provider-internal effort.

### Fixed

- Bundled semantic-review prompts request hash-matched candidate overlays for
  omitted hunks in truncated packets and still fail closed on missing or stale
  overlay evidence (NF-2026-00931).
- Bundled task creation checks required outputs; terminal events distinguish
  validation failure from provider timeout and record typed rate limits.
- Dashboard snapshot quarantine detail is bounded.

### Not in this release

- Full Playbook stage gates, LSP index integration, causal reasoning-quality
  measurement, and Muse/OpenCode worker qualification remain incomplete.

## 0.11.52 — 2026-09-20

### Added

- The wave mini-roadmap now shows the current wave's goals as a live checklist
  joined to each goal's task states, rather than a static list.
- Bundled runtime: semantic review scope is bounded to a candidate's exact
  changed segments, leading with the authenticated changed hunks and only the
  graph-connected callers and tests in the scoped audit, and failing closed on
  missing or stale changed-segment evidence.
- Bundled runtime: Source Graph ships a bounded LSP transport with fail-closed
  definition classification over a private workspace. LSP index integration is
  not included.

### Fixed

- Bundled runtime: blocked-rework recovery lets a strictly later terminal
  failure supersede a stale retained predecessor, re-deriving the predecessor
  from the failure's sealed delta (NF-2026-00515).

### Not in this release

- LSP index integration, the full stage-gated Playbook, reasoning matched to
  an accepted outcome, and Muse/OpenCode worker qualification remain
  incomplete.

## 0.11.51 — 2026-09-20

### Added

- Bundled SDLC case receipts and MCP surfaces link stages to exact canonical
  task identities. Full stage-gated Playbook transitions remain in progress.
- VS Code LM records the reasoning option actually handed to `sendRequest`
  and the model-reported context capacity, with provider-internal state kept
  unknown. Accepted-task metrics distinguish complete, incomplete and
  unverified event histories.

### Fixed

- OpenCode worker MCP registration uses the bounded `awh` alias without a
  duplicate legacy alias. VS Code LM worker requests retain required outputs
  and recover from oversized tool input.
- Manager cost-ledger summaries report bounded coverage; Source Graph retains
  JS/TS call-site coordinates for later LSP qualification. The LSP resolver
  and Semantic Review delta scope are not shipped as complete features.

## 0.11.50 — 2026-09-19

### Added

- The identity strip includes a wave mini-roadmap info popup for the
  current in-progress, current or active Roadmap wave.
- VS Code language-model requests apply a declared effort option only
  when the selected model exposes selectable keys that honor the
  canonical profile; otherwise the host records unsupported,
  provider-default, unverifiable or capability-ceiling and does not
  claim an applied value. Model context capacity is recorded from
  `maxInputTokens` and is never used to pad the prompt. The bundled
  runtime also applies the same verified effort and context receipts on
  CLI worker launches.

### Fixed

- The bundled reviewer retained stream also compacts
  `assistant.reasoning_delta` events so a long thinking turn does not
  refuse a completed review.
- Sparse-worktree VS Code raster fixture seeding and the sandbox-safe
  OpenCode config check are repository-only test/manager work and are
  not packaged as VSIX features.

## 0.11.49 — 2026-09-19

### Added

- Outcome-linked NeedFix metrics are included in the bundled runtime; the
  source repository release includes a receipt-authenticated accepted-task
  evaluation corpus, which is not packaged in the VSIX.

### Fixed

- OpenCode's global MCP registration uses the short `awh` alias and is not
  pinned to the AIWorkHub repository.
- The bundled SDLC metrics reader uses the shared read-only SQLite connector
  for paths containing URI-significant characters such as `#`.
- The Windows and OpenCode fixes in the 0.11.45-0.11.48 development notes below
  ship together here; those intermediate numbers were not separately tagged.

## 0.11.48 — 2026-09-16

### Fixed

- OpenCode's model list in Settings was still missing many installed models
  (nemotron and several others among them) even after last release's cache
  fix -- the compact list shared its row budget unfairly across providers, so
  a provider you had individually toggled models for many times before could
  crowd out one you had barely touched yet. The budget is now large enough
  that today's full catalog fits without crowding anyone out.

## 0.11.47 — 2026-09-16

### Fixed

- OpenCode's model list in Settings now stays current regardless of which
  panel you opened first -- it previously only showed installed models after
  the Workforce view had loaded at least once in the same session.

## 0.11.46 — 2026-09-16

### Fixed

- Windows: worker launches no longer fail with an unexplained authority-key
  error. A freshly created key could still be refused by last release's
  security check because nothing had hardened its permissions to match; it
  now is, before the key is ever used.
- Windows: OpenCode now appears in model settings when it's actually
  installed, instead of being refused outright before it was ever looked for.

## 0.11.45 — 2026-09-16

### Fixed

- Windows: Claude Code can now hold the manager seat. The venv launcher
  interposes a redirector process between the MCP server and `claude.exe`;
  identity verification now walks past that one known hop instead of refusing
  because the direct parent process wasn't `claude.exe`.
- Windows: native-CLI sandboxing works on capable hosts again. A required
  security API was being looked up in the wrong system library, so every
  Windows 11 host reported AppContainer confinement as unavailable even when
  it wasn't.

## 0.11.44 — 2026-09-15

### Fixed

- Windows: creating a task no longer stalls. A child process that inherited the
  MCP server's JSON-RPC stdin pipe hung before running its own first
  instruction, so every `git` the coordinator ran burned its whole timeout and
  `aiworkhub_task_create` appeared frozen — it now answers in 0.09 s instead of
  120 s.
- Windows: installed tools are measured again. Node and Ruff reported empty
  version facts, so a card requiring `node>=20.0.0` and `ruff>=0.12` was refused
  as unwinnable on a machine that had Node v22.16.0 and Ruff 0.16.1.
- Windows: the authority key is protected properly. It no longer follows a
  symlink, and its owner and ACL are checked against the security descriptor of
  the open file rather than trusted unconditionally.
- Windows: the reconciler heartbeat is readable again, so health reports stop
  showing a durable status that is present as missing.
- Windows: reviewer cards no longer stay stuck in `processing` — every terminal
  intent read failed, so no reservation could ever be completed.
- Windows: connecting a repository works again. A valid project manifest was
  read as unreadable because Node reports no device for a path it can open.

## 0.11.43 — 2026-09-15

### Added

- The manager can now make small, hash-bound range edits directly through the
  MCP semantic-edit tools workers already use, instead of only reading and
  reasoning about code.
- A new read-only `aiworkhub_dashboard_skills` MCP surface reports measured
  skill-selection coverage: how many recorded receipts actually selected and
  injected a skill, and the streak of recent receipts that injected nothing.
  An unreadable skill store reports "not measured" with a reason instead of a
  healthy-looking zero.
- A new read-only attempt-trajectory export composes one request's audit
  history, process lifecycle, artifacts and usage into a single canonical
  JSON document, with unmeasured fields reported as `UNKNOWN` rather than
  guessed.

### Fixed

- Source Graph's `calls` mode now resolves a query to the one symbol that
  actually defines the queried name before returning call edges, instead of
  also matching every import, decorator or annotation that merely mentions
  it.
- The Windows sandbox report now names the exact measured cause native CLI
  execution was refused — AppContainer APIs unavailable, the execution path
  not wired to them, or the platform is not Windows — instead of one fixed
  blocker code. This does not change, and does not claim, which Windows
  routes are launchable.
- Oversized Source Graph analytic-mode results from the worker AI-tools MCP
  Source Graph route are now spilled to a repository-scoped store before
  being trimmed for display, so the full original stays retrievable instead
  of being discarded the moment it is truncated. The store has no eviction,
  TTL or size cap yet.
- A duplicate launch request for a task already attached to a live worker now
  returns the existing claim instead of recording a new blocked episode that
  could overwrite the original worker's ownership.
- The compact-counter formatter keeps its extraction seam self-contained for
  the test harness; the four-significant-digit rendering shipped in 0.11.42
  is unchanged.

## 0.11.42 — 2026-09-15

### Fixed

- The Models view keeps every provider visible and keeps the routes you
  explicitly configured, even when a bounded catalog read comes back short.
  Rows are selected per provider after all providers have been seen, and routes
  named in `.aiworkhub/config/models.json` are reserved under both the identity
  they were written with and the canonical policy identity the catalog row
  carries, so a vendor-keyed OpenCode decision still pins its own row. Past the
  hard ceiling, pins that do not fit are counted as refused rather than dropped
  silently.
- Model counts no longer present an upstream-truncated list as an exact total.
  Each row is labelled by the bound that produced it — `declared, not
  discovered`, `configured, origin unknown past the host bound`, `configured,
  past the source bound` — and the view names the host that cut the tail rather
  than attributing the editor host's cap to OpenCode rows.
- Compact counters keep four significant digits, so 1000 reads as `1k` and 1001
  as `1.001k` instead of collapsing to one label; a mantissa rounding up to 1000
  promotes its tier, so 999999999 reads as `1B`. The decimal separator follows
  your locale.

## 0.11.41 — 2026-09-14

### Fixed

- Windows native-CLI workers now launch inside the repo-scoped AppContainer
  profile and its kill-on-close Job Object: the launcher declares that backend
  with the canonical repository identity and refuses to spawn without it, and
  the supervisor accepts no other spelling. The confinement report states the
  boundary actually in force rather than a fixed answer, so a host that does
  not qualify is still reported as bounded by process-tree lifetime only.
  Proved by fake-Windows behaviour tests over the real launch path; no
  live-Windows execution evidence is claimed yet.
- A Windows extension host resuming from idle no longer loses repository
  discovery to one transient handle, sharing or lock fault. The manifest read
  now retries exactly once, only for an authenticated transient cause, on a
  brand-new descriptor that repeats every symlink, regular-file and identity
  check. A missing, malformed, foreign or otherwise invalid manifest still
  fails closed on the first attempt, with no sleep and no second retry.

## 0.11.40 — 2026-09-14

### Fixed

- Rejected validation-only candidates can no longer loop through provider-free
  replay; the next rework claim must run the selected worker.
- Parent rejection no longer finalizes or cancels unrelated reviewer tasks.

## 0.11.39 — 2026-09-14

### Fixed

- Automatic review recovery now advances the pending reservation cursor through
  the action actually selected. A deferred first chain no longer loops back to
  itself and prevents later ready review chains from running in the same pass.

## 0.11.38 — 2026-09-14

### Fixed

- Automatic review recovery now advances up to six reservable lifecycle
  actions per reconciler pass and continues across deferred chains, eliminating
  the one-action starvation loop while retaining bounded interactive headroom.
- Task MCP writer serialization, validation replay authority, reviewer process
  cleanup and callback initialization fixes reduce recurring mechanical
  failures and SQLite lock contention.

## 0.11.37 — 2026-09-14

### Fixed

- Reconciler review recovery advances one durable lifecycle action per scan so
  stalled-review repair no longer blocks unrelated Task MCP operations for
  several minutes.

## 0.11.36 — 2026-09-13

### Fixed

- Toolchain receipt production and validation now share the same bounded file
  fingerprint, so large real-world executables no longer trigger false identity
  drift during provider-free replay.

## 0.11.35 — 2026-09-13

### Fixed

- Durable toolchain snapshots are executable-identity checked before reuse;
  stale cache facts are re-derived rather than poisoning provider-free
  validation replay before its first declared command.

## 0.11.34 — 2026-09-13

### Fixed

- Validation-only replay preserves non-empty `read_first` requirements in the
  signed toolchain identity, avoiding false cache-identity failures before
  validation command 1.

## 0.11.33 — 2026-09-13

### Fixed

- Repeated validation-only replay retains the exact authenticated worker MCP
  gate through mechanical validation failures, with fail-closed identity and
  retained-path binding.

## 0.11.32 — 2026-09-13

### Fixed

- Validation-only replay accepts the exact authenticated retained delta when
  the canonical parent has advanced, without widening ordinary unchanged-file
  allowances.

## 0.11.31 — 2026-09-13

### Fixed

- Retained-candidate validation replay carries the full signed task identity,
  eliminating false `toolchain_authority_receipt_card_identity_mismatch`
  failures while keeping receipts request-bound.

## 0.11.30 — 2026-09-13

### Fixed

- Reconciliation materializes missing automatic-review children for sealed
  review-ready candidates, closing the zero-child review stall without manual
  reviewer launches.
- Mechanical review parks, retained-delta reroutes, pending launch failures and
  blocked-review learning identities preserve their authoritative state across
  retries.
- Read-only analysis and research complete without mutation-only validation or
  reviewer requirements.
- OpenCode isolated workers receive authentication, support classic Snap under
  Landlock, and record capacity refusals as explicit provider evidence.
- VS Code LM finalization preserves valid partial finals while failing closed
  on contradictory or unauthenticated terminal evidence.

## 0.11.29 — 2026-09-13

### Added

- Repository Settings displays discovered OpenCode identities as exact model
  children under a collapsible OpenCode family instead of flattening every
  provider and model into one level.

### Fixed

- The Models snapshot reuses cached environment-preflight discovery, avoiding
  a duplicate `opencode models` process on each Settings refresh.
- VS Code LM quality reviewers now have one request-bound terminal submission
  contract, removing the conflicting printed-JSON instruction that caused
  provider-independent review failures.
- Reconciliation restores missing automatic-review chains for sealed
  `review_ready` candidates and no longer lets stale manager-ready projections
  starve current work.
- Every worker backend now enforces the same monotonic hard timeout, and the
  validation sandbox preserves explicit pytest project imports without
  weakening trusted-runtime ordering.

## 0.11.28 — 2026-09-12

### Fixed

- Completed automatic-review receipts remain discoverable after reviewer-card
  archival, preventing already-finished correctness and security work from
  being reported as missing at manager acceptance.

## 0.11.27 — 2026-09-12

### Fixed

- Automatic quality review can fail over to another eligible reviewer route
  after a mechanical route failure and can recover authenticated chains that
  an older runtime stopped only because no route was available.
- OpenCode JSON/SSE event capture now separates top-level terminal evidence
  from child sessions and deduplicates token, cache, and cost totals.

### Added

- A fail-closed OpenCode CLI runtime foundation with exact provider/model
  identities, Linux executable resolution, JSON command construction, and a
  request-local default-deny worker tool policy.

### Limitations

- OpenCode workforce discovery, task-route wiring, dashboard model selection,
  and a live canary remain pending; the adapter is not production-selectable
  in this release.
- Cross-process SQLite single-writer ownership remains open.

## 0.11.26 — 2026-09-11

### Fixed

- `record_launch_blocker` tolerates an unready/absent storage manifest
  instead of a fail-closed storage error masking the real launch-rejection
  reason.
- Workforce catalog rows now carry explicit manager/implementation-worker/
  reviewer role booleans with safe legacy defaults; Codex routes are always
  manager-only.
- The AppContainer-supervisor-identity launch seam and its platform
  dependency are declared in both governance gates that track this.

### Added

- Research: a provenance-pinned Ponytail adoption contract added to the
  universal-development-skills artifact.

### Known issues

- Four pre-existing regressions remain open (tracked as NF-2026-00796 and
  NF-2026-00798): automatic quality-review launch, a toolchain-cache
  finalization check, MCP write-gate visibility, and Source Graph bootstrap
  ordering in `server.main()`.

### Validation

- Full suite: 10,188 passed, 7 failed (the known issues above), 45 skipped.

## 0.11.25 — 2026-09-10

### Fixed

- Worker and reviewer finalization now defer manager notification until the
  system-owned correctness, security, and code-quality chain is complete.
- One authenticated manager-ready aggregate binds the exact candidate and all
  reviewer evidence, then publishes one atomic callback for manager action.
- Review automation no longer accepts the target, closes its NeedFix, or blocks
  later chains while the verified manager decides.
- Launch-time output validation now uses the persisted expanded-template
  provenance instead of misclassifying valid task contracts.
- Legacy review receipts remain compatible and are excluded from the new
  manager-ready queue.

### Validation

- The complete Python suite passes: 10,200 passed and 44 skipped.

## 0.11.24 — 2026-09-10

### Fixed

- Windows Source Graph refresh safely recovers a stale retained identity only
  after a non-signalling PID absence proof; live, recycled, and unprovable PIDs
  remain fenced and are never signalled.
- Shutdown mutates retained ownership only for the exact locally owned process,
  preventing reload from persisting a foreign `stopping` fence.
- Stopped/fenced refresh is now reported as non-refreshable and cannot pass code
  preflight merely because an older generation remains readable.

### Validation

- The Windows lifecycle simulations and focused Source Graph/preflight suite
  pass on Linux; owner-machine Windows live qualification remains pending.

## 0.11.23 — 2026-09-10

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

## 0.11.22 — 2026-09-10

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

## 0.11.21 — 2026-09-10

### Fixed

- Authenticated parse-broken repair launch now accepts request-scoped
  overlay evidence at prefetch, hides stale canonical symbols, and fails
  closed on identity, hash, or scope mismatch.
- Dashboard Tool Recipes, Skills, and Semantic Edit telemetry classify
  unavailable evidence separately from a measured zero (NF722).
- Compatibility repair (NF757).
- Release CI provenance requires a completed successful push run for the
  exact tag commit.

## 0.11.20 — 2026-09-10

### Fixed

- Source Graph `deadmethods` now reports exact entrypoint truth (NF568).
- Nested quality-review findings now normalize to the canonical finding
  schema (NF747).
- Quality review now delivers a single reviewer packet (NF748).

## 0.11.19 — 2026-09-09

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

## 0.11.18 — 2026-09-09

### Fixed

- Reviewer launch and background packet preparation now agree on canonical
  review-ready state. State-less wait telemetry no longer blocks a valid
  quality review before provider start, and stale targets remain rejected.

## 0.11.17 — 2026-09-09

### Fixed

- Repeated identical missing required-create responses now stop with the typed
  `vscode_lm_finalization_nonprogress` result after one exact `v3_create`
  correction. If the rejected path changes, the new identity still gets one
  repair turn and can complete normally.

## 0.11.16 — 2026-09-09

### Fixed

- Python module validations no longer fail solely because the exact running
  interpreter comes from a hosted toolcache with permissive file mode; the
  trust exception remains identity-bound and other world-writable targets are
  still rejected.

## 0.11.15 — 2026-09-09

### Fixed

- Code workers with no required-output delta are now cancelled at the bounded,
  timeout-derived deadline with an exact terminal reason, preventing a warning
  from being followed by the remainder of a long runaway provider session.

## 0.11.14 — 2026-09-09

### Fixed

- Retained rework cards no longer fail before worker launch when review
  evidence names an already-landed system prerequisite outside the card's
  write scope; the prerequisite remains explicit in the sealed contract.

## 0.11.13 — 2026-09-09

### Fixed

- Editor-hosted reviewers submit durable verdicts through the bridge, and the
  workforce capability row reports that dispatch surface truth.
- Sandbox validation distinguishes unavailable Python semaphore support from
  candidate failure before running multiprocessing-dependent checks.
- Kilo/Grok usage captures nested cache counters and additive per-call cost
  without inflating snapshot token totals.
- Claude-only deferred-schema guidance stays out of every other worker prompt.

## 0.11.12 — 2026-09-09

### Fixed

- Workforce rows distinguish launch readiness from historical and current
  route execution evidence, including terminal provider failures.
- Text and native VS Code LM workers continue bounded semantic staging until
  every required edit/create is present and identify the exact missing path and
  action after each correction.
- Fully staged output finalizes locally without another model turn; repeated
  refusal ends with a stable semantic-stage error rather than a broad limit.

## 0.11.11 — 2026-09-09

### Fixed

- Native Codex workers receive an explicit role-scoped MCP `enabled_tools`
  contract, including Source Graph, semantic editing and validation.
- Codex launch now fails closed on a missing code-worker tool contract, while
  Claude-only deferred-schema guidance stays limited to the Claude CLI.

## 0.11.10 — 2026-09-09

### Fixed

- A pending retry with a retained rework delta can be rerouted to an available
  workforce route without discarding the candidate.
- Bare Python validation commands resolve to the trusted canonical interpreter
  before the worker sandbox runs them, matching coordinator finalization.

## 0.11.9 — 2026-09-09

### Added

- Workers are now told which AIWorkHub tool replaces each thing they are told
  not to do, instead of only being told not to do it.
- A worker that genuinely has to make a raw edit can declare why, and the
  declaration is recorded. Taking one of the three legitimate exceptions no
  longer looks the same as ignoring the rule.
- How much of each run's editing went through the semantic editor is measured
  and attached to the result. It is a measurement, not a gate.
- A relaunch that cannot come out differently is refused, and the refusal says
  what to do instead.
- A reviewer sees the earlier rounds' findings for the same task, with line
  numbers only where the file has not changed since.

### Fixed

- Six of the nine model transports were told their tools were blocked when
  nothing blocked them, and three of those were told it while their tool
  surface refuses more completely than any flag could. Each transport is now
  told what is actually true for it.
- Workers no longer receive the raw file editor. The semantic editor does the
  same job with a hash check, and the raw one was being reached for first in
  95% of edits. Creating a new file is unaffected.
- Eleven contract and smoke gates that had never run now run.
- An accept or a reject is written into the session store, so a rework worker
  starts with its predecessor's decision instead of nothing.

## 0.11.8 — 2026-09-08

### Fixed

- The validation sandbox could not install its seccomp filter on a
  position-independent interpreter, which is what most systems ship. The
  process died without a message instead, so validation runs failed with no
  explanation on those machines.

## 0.11.7 — 2026-09-08

### Fixed

- Manager startup left a background thread running on every call, which made
  validation runs that fork unstable on smaller machines. The sweep now runs
  when someone asks for it, and the reconciler owns it otherwise.

## 0.11.6 — 2026-09-08

### Added

- A tool-recipe run surface with usage evidence: the Tool Recipes panel now
  separates recipes that have run from the ones nobody has used, and reports
  who ran each. Seven operator recipes ship as package modules, so they work in
  every repository AIWorkHub manages instead of only in its own checkout.
- An accept preview that answers what would block an acceptance before any
  candidate tree is built.
- Skill usage evidence: a decision now records which skills the card received
  and the actor that produced the outcome, so a skill's activation evidence is
  measured rather than typed.

### Changed

- Manager bootstrap sends its contract once per session and the live identity
  every time, and folds in the repository and task-health facts that used to
  need two more calls.
- Task, NeedFix and review tools answer with receipts instead of echoing back
  the text the caller just sent.
- Reviewers receive the diff and the validation output the review packet always
  promised, for the one lens they were launched for.

### Fixed

- A rework worker now receives the measured failure from the attempt that
  preceded it instead of rediscovering it.
- The automatic reviewer launch driver works again; reviewers no longer have to
  be launched by hand.
- Task usage records carry their topic, so cost and routing views stop
  reporting a third of all work as unknown.
- The operator recipe scripts are shipped with the package; they were never
  committed and could not run outside a developer's own working copy.

### Fixed (release plumbing)

- Release qualification could not run at all: it installed pytest without the
  parallel plugin the project requires, so every platform job failed in under
  half a minute without running a test.
- Two seeding tests measured the toolchain of the machine that ran them, so
  the release qualified locally and failed on CI.

## 0.11.5 — 2026-09-08

### Fixed

- Read-only research and quality-review tasks can finish after successful
  verification. Both acceptance paths now retain the required outcome receipt
  and continue to reject missing or mismatched evidence.

## 0.11.4 — 2026-09-08

### Fixed

- Validation commands can update timestamps on their authenticated scratch files
  through the metadata broker, including Python and Node file-descriptor calls.
  File ownership and path restrictions remain enforced.
- Windows job and file metadata structures now share canonical declarations
  across process supervision, file operations and temporary-file handling.
- Successful task rework preserves the authenticated candidate across review
  rejection and verifies retained artifacts before restoring the same attempt.

## 0.11.3 — 2026-09-07

### Fixed

- Skills are mined from the repository's own correction record instead of
  written by hand, and a candidate must recur across three separate cards
  before it is offered.
- A skill declared at a lower risk tier now applies to higher-risk work, and
  cards can finally declare which skills they want on the path they are
  actually created on.
- A transient provider failure, an expired credential and a real defect are
  told apart. Work is no longer discarded when a credential expires at the end
  of a run.
- A model the account cannot use is switched off after it fails, instead of
  taking another hundred launches.
- The dashboard cards say loading before they say nothing.
