# Product bug list

Confirmed bugs in BYO, for anyone using the MCP server or the `byo` launcher.
It covers both repositories:
[BYO-Firmware-MCP](https://github.com/JasonPeng2019/BYO-Firmware-MCP) (the server)
and [BYO-Installer](https://github.com/JasonPeng2019/BYO-Installer) (the launcher
and packages).

Each bug has two statuses, because a fix reaches the source before it reaches a
package:

- **Open-source version:** the source on the `chore/Proto-0.04` branch of the two
  repositories.
- **Compiled product:** the installable packages. This means the published
  [0.1.14 preview](https://github.com/buh07/BYO-Releases/releases/tag/v0.1.14) and
  the older previews. The 0.1.14 packages were built from server commit
  `bf0068fe` and Installer commit `c3102982`. The source still says version
  0.1.14, so go by the commit, not the version number.

| # | Bug | Open-source version | Compiled product |
| --- | --- | --- | --- |
| 1 | [A refused `action_batch` step can give the wrong code](#1-a-refused-action_batch-step-can-give-the-wrong-code) | Fixed 2026-12-23 | **Not fixed** |
| 2 | [`record-review --kind diff` does not say it needs Git](#2-record-review---kind-diff-does-not-say-it-needs-git) | Fixed 2026-12-23 | **Not fixed** |
| 3 | [Setup-lite accepts a badly written erase sector](#3-setup-lite-accepts-a-badly-written-erase-sector) | Fixed 2026-12-23 | **Not fixed** |
| 4 | [Some documentation is out of date](#4-some-documentation-is-out-of-date) | Fixed 2026-12-23 | **Not fixed** |

None of these lets a refused operation reach the board.

## 1. A refused `action_batch` step can give the wrong code

**Where:** server, `action_batch` on a setup-lite board.

**What happens:** when a safety check refuses a step, the batch can report
`safety/lite-containment-refused` ("outside the allowed area") even when the real
reason is different, such as missing erase-sector information. The step is still
refused correctly, and the message text gives the real reason.

**Until you have the fix:** read the `message`, not only the `code`, or run the
step on its own.

**Fix:** the batch reports the refusal's own code, for example
`safety/geometry-incomplete` or `safety/lite-flash-evidence-unavailable`.

## 2. `record-review --kind diff` does not say it needs Git

**Where:** launcher, `byo workflow tool record-review --kind diff`.

**What happens:** in a project that is not a Git repository, the command fails
with only `failed to capture reviewed git diff`. It does not say that a Git
repository is needed.

**Until you have the fix:** run `git init` in the project, then try again.

**Fix:** the error says the project must be a Git repository, suggests `git init`,
and includes Git's own message. A missing Git program is also named.

## 3. Setup-lite accepts a badly written erase sector

**Where:** server, `continue_setup` during setup-lite.

**What happens:** setup checks that `flash.erase_sectors` is a list, but not what
is in it. An entry such as `"0x08000000-0x08000800"`, or one without `end`, is
saved. Flashing is refused later with a message to redo setup, instead of setup
refusing the entry straight away.

**Until you have the fix:** write each sector as an object with `start` and an
`end` just past the last byte, for example
`{"start": "0x08000000", "end": "0x08000800"}`. If flashing is already refused for
this reason, run setup-lite again with corrected entries.

**Fix:** setup refuses the entry with `setup/lite-confirmation-invalid` and names
it, for example `flash.erase_sectors[0]`. Setup stays open, so you can correct the
answer and send it again. A board saved earlier with a bad entry still loads, but
flashing stays refused until you run setup-lite again.

## 4. Some documentation is out of date

**Where:** the documentation that goes with the compiled versions.

**What was wrong:**

- `connect` was described as taking only a `board_id`. A no-setup board may also
  take `probe_uid`, and either `target` or (in 0.1.14) `device_pack`.
- The 0.1.14 documentation said C/C++ analysis was `unavailable` in installed
  packages. It works: those packages include their own clangd.
- The server reference left out the raw tools and a few others, including
  `get_capabilities` and `downgrade`.
- It did not say what a correct `erase_sectors` entry looks like in full.

**Until you have the fix:** use the documentation on the `chore/Proto-0.04` branch,
and the live tool list for the exact inputs of the version you run.

**Fix:** the documents in both repositories now match the code.
