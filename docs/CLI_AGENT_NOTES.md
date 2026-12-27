# Agent CLI tasks · operational notes

## Accepted timing window after completion (PR #4, issue 6)

The keeper records the result and releases its concurrency slot when the process exits. A client polling status can see `done` just before the slot becomes available. With a one-task limit, immediately starting another task may return a capacity error. The first report is already saved and the second task was never queued.

On a local macOS run, all five immediate starts after polling hit this window. All five starts after the originating process delivered its completion notice succeeded. These are deliberately tight loops. They do not measure how frequently this happens in ordinary use. The test `test_full_access_is_a_choice_of_its_own` can encounter this timing window between two launches.

Wait for the keeper to exit before retrying a refused start. Revisit this if ordinary resident turns hit it or if a client needs to chain tasks directly from status changes.

## Detached descendants and restricted process listings

The keeper can stop its own process group even after the CLI exits. It also checks the family of a live CLI and looks for the task marker in other sessions where the OS allows it.

A detached child whose parent has already exited can be missed if its marker is unavailable. The same limitation applies to recovery after the keeper itself is forcibly killed when the OS cannot identify marked processes. A saved numeric process group alone is insufficient proof of ownership after a restart.

Revisit if a task writes after its report is finalized on a supported deployment. Record the platform, CLI version, how it was stopped, and whether the child started another session. Omit task contents and environment values.
