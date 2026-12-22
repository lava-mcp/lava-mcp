"""MCP prompts: ready-made LAVA workflows a client can offer as slash commands."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

PREAMBLE = """\
Common rules:
- Read before acting. Never submit, resubmit, cancel or open sessions unless the \
prompt says the user asked for it.
- Back every claim with evidence: a job ID plus a log line (get_job_logs start/end) \
or a job URL. If the evidence doesn't settle it, say "can't tell" and say what would.
- Ask before anything that changes state: submit, resubmit, cancel, flashing, or \
opening a session.
- Never print tokens, keys, connect scripts or `.key` files. Refer to remote artifact \
tokens by NAME only.
- If the user's token can't see a job (it's personal or private), say so and stop. \
Don't guess.
"""


def _render(body: str) -> str:
    """Put the shared rules in front of a prompt's own text."""
    return PREAMBLE + "\n" + body


def triage_job(
    job_id: Annotated[str, Field(description="The LAVA job ID")],
) -> str:
    """Work out why a job failed and who should fix it."""
    return _render(f"""\
Triage LAVA job {job_id}.
1. Call `get_job`: record the state, health, device, device_type, submitter and \
timings, and the metadata (build, source and CI links). Then call `find_job_errors` \
for the failure comment, the error and exception log lines, and failed test cases by \
suite.
2. Find the failing action and read the log around it with `get_job_logs` (narrow \
start/end; use `get_job_log_count` to size the range). Use `get_job_definition` to \
see what was requested.
3. Separate the board from the change:
   - `get_device` gives the board's health and its recent health checks.
   - `get_job_stats(device=…, hours=72)` and `get_job_stats(device=…, \
health_check=true)` show whether the board fails for everyone.
   - Find the last passing job on the same board with the same kind of definition \
(`list_jobs(device=…, health="Complete")`), and diff it as in compare_jobs.
   - Check whether the same build or definition fails on other boards (`list_jobs` \
filtered by device_type and the same metadata).
   - If the device or env config matters, read it with `get_job_configuration`. Use \
only what you need; it can hold lab credentials.
4. Classify it, with evidence, as one of:
   - **build/image**: missing or bad artifact, a 404 or checksum mismatch, a kernel \
panic or no login on several boards;
   - **job definition**: validation error, wrong deploy or boot parameters, bad \
timeouts. Compare against `find_boot_template` for this device_type;
   - **test**: the boot was fine, but a test definition failed or errored;
   - **lab/infra**: the board fails across unrelated jobs, power or serial errors, a \
dispatcher or worker error (`list_workers`), download timeouts or 403s, the health \
check is failing;
   - **flaky/unknown**: the same job passes elsewhere and the board is healthy.
5. Report in five lines or fewer: the first real error (log line link), the stage \
(deploy/boot/test), what failed, the likely cause, the category, who should fix it \
(submitter/project, test author or lab admin), and a suggested next step. Don't \
resubmit.
""")


def compare_jobs(
    good_job_id: Annotated[str, Field(description="A passing job's ID")],
    bad_job_id: Annotated[str, Field(description="A failing job's ID")],
) -> str:
    """Find what differs between a passing and a failing job."""
    return _render(f"""\
Compare LAVA jobs {good_job_id} (good) and {bad_job_id} (bad).
1. Call `get_job` on both. Compare the device, device_type, worker, submitter and \
metadata.
2. Diff the definitions from `get_job_definition`: artifact URLs, headers (names \
only), deploy and boot parameters, timeouts, test definitions and revisions, tags and \
context.
3. Diff `get_job_configuration` (device dictionary and env) only if the boards differ.
4. From `get_job_logs`, compare:
   - the image or firmware version and build-ID strings printed at each boot stage;
   - how far the boot got (the last stage reached);
   - new kernel warnings, oopses or errors in the bad job.
5. Call `get_job_results` on both and list the cases that changed result.
6. Report the smallest set of differences that explains the change, ranked by \
likelihood.
""")


def board_health(
    device: Annotated[str | None, Field(description="A board's hostname")] = None,
    device_type: Annotated[
        str | None,
        Field(description="A device type, to check each of its boards instead"),
    ] = None,
) -> str:
    """Check whether a board is healthy, or is the problem."""
    if device:
        target = f"LAVA board {device}"
        name = device
    elif device_type:
        target = (
            f"each LAVA board of device type {device_type} (`list_devices`), and "
            "summarise per board"
        )
        name = "<board>"
    else:
        raise ValueError("give a device or a device_type")
    return _render(f"""\
Check the health of {target}.
1. Call `get_device` for its health, state, tags, worker and current job, then check \
that its worker is online with `list_workers`.
2. Call `get_job_stats(device={name}, health_check=true, hours=168)` and \
`get_job_stats(device={name}, hours=48)`.
3. For the last two failed health checks (`list_jobs(device={name}, \
health_check=true, health="Incomplete")`, or the stats breakdown), run \
`find_job_errors`. Note whether they fail at the same step.
4. Compare it with other boards of the same device_type (`list_devices`, \
`get_job_stats(device_type=…)`).
5. Report: healthy / flaky / broken (since when: the first failing health check), \
the recurring failure step with job IDs, and whether this looks like this board or \
the whole device type. Suggest which lab action to take, but don't change health \
yourself.
""")


def lab_health(
    device_type: Annotated[
        str | None, Field(description="Only this device type")
    ] = None,
    hours: Annotated[str, Field(description="How far back to look, in hours")] = "24",
) -> str:
    """Summarise the lab: what's broken, what's queued, what's failing."""
    scope = f" for device type {device_type}" if device_type else ""
    return _render(f"""\
Summarise LAVA lab health{scope} over the last {hours} hours.
1. Call `get_lab_health` and `list_workers`. List workers that are offline or not \
Good, and devices that are Bad, in Maintenance, or Unknown with no recent health \
check.
2. Call `get_running` and `get_queue`. Flag device types with queued jobs but no \
Good, idle boards, and give the oldest wait time per device type.
3. Call `get_job_stats(hours={hours})`, then `get_job_stats(health_check=true, \
hours={hours})`. Break it down by device type: complete rate, and Incomplete counts.
4. For the 3 device types or boards with the worst health-check rate, run \
`find_job_errors` on one recent failure each to name the step.
5. Report as a short table (device type, Good/total boards, queue, job and \
health-check complete rate, top failure) plus three or fewer bullets of action items.
""")


def choose_boot_template(
    device_type: Annotated[str, Field(description="The device type to boot")],
    artifact_url: Annotated[
        str | None, Field(description="The artifact to deploy, if known")
    ] = None,
) -> str:
    """Find a known-good job to base a new job on."""
    artifact = f" and artifact {artifact_url}" if artifact_url else ""
    return _render(f"""\
Find a deploy+boot template for device type {device_type}{artifact}.
1. If an artifact URL is given, call `find_boot_template(artifact_url, device_type)`. \
Otherwise call `list_jobs(device_type=…, health="Complete", health_check=false)` and \
take recent jobs.
2. For the top 2–3 candidates, call `get_job_definition` and `get_job`. Prefer recent \
jobs from the same build source (metadata) and the same deploy method. Avoid health \
checks and interactive-session jobs.
3. For the chosen job's deploy and boot methods, read the matching pages with \
`read_lava_docs` (list `doc/content/technical-references/` first, and read only those \
pages).
4. Return the template's deploy and boot actions. Mark what to change (URLs, test \
definitions) and what to keep (artifact auth headers: list the token NAMES the job \
needs, and check the user has them with `list_remote_artifact_tokens`. Never give \
values; storage and partition parameters; timeouts; tags).
5. If a test should be able to stop the job early, check whether this LAVA has `lava-job-end`: `read_lava_docs("lava_dispatcher/lava_test_shell/lava-job-end")` succeeds only where it does. If so, a test step can run `lava-job-end complete|incomplete [reason]` to end the job at once (later steps and actions are skipped; the board is still powered off). It is refused in multinode jobs and does not work in `interactive:` tests. Without it, use `lava-test-raise` to fail the job.
6. Ask before submitting. If the user wants it, run `validate_job` first.
""")


def board_session(
    device_type: Annotated[str, Field(description="The device type to use")],
    device: Annotated[
        str | None, Field(description="A specific board's hostname")
    ] = None,
    artifact_url: Annotated[
        str | None, Field(description="An artifact to stage in the session")
    ] = None,
    console: Annotated[
        str | None, Field(description="'true' to also get the serial console")
    ] = None,
) -> str:
    """Get an interactive shell beside a board, e.g. for flashing, bring-up or recovery."""
    target = device or f"a free {device_type} board"
    wants = []
    if artifact_url:
        wants.append(f"Stage {artifact_url} in the session.")
    if console and console.lower() in ("1", "true", "yes"):
        wants.append("The serial console is wanted too.")
    extra = (" " + " ".join(wants)) if wants else ""
    return _render(f"""\
Open an interactive board session on {target}.{extra}
1. Preflight: call `get_device` (or `list_devices`) and check that there's a Good or \
Unknown board tagged for remote access. If console is wanted, run \
`check_serial_console_support`. Use `get_qdl_info` when flashing over QDL.
2. Check `list_board_sessions`, and reuse an open session the user owns rather than \
opening another. If a specific device is wanted, check `get_device` to see whether \
it's Idle, and who holds it if it isn't. Never take a board that's Running another \
user's job.
3. Confirm with the user (this holds a board), then call \
`open_board_session(device_type, device=…, console=…, downloads=[{{url, headers: \
{{Authorization: <token NAME>}}}}])`. Keep it private (the default). Report the \
session_id, console_session_id and job_id, and the expected /lava-downloads paths.
4. Drive the board with `run_device_command` (power_on/off, hard_reset, \
recovery_mode or the board's user commands) and `run_in_session` (give long flashes \
a bigger timeout). For a human shell, use `attach_shell`: tell the user to run \
`fetch_command`, then `connect_command`, straight away.
5. Before closing, if you flashed anything, put the board back the way it was: \
re-flash its stock image (the latest passing health check's artifacts, via \
`get_job_definition`), power-cycle, and check over the console that it reaches \
login. Say if you couldn't.
6. When done, or on any error that ends the work, call \
`close_board_session(session_id)` to free the board (pass result="incomplete" and a \
reason if the work failed). Always mention the session if you leave it open.
""")


def verify_build(
    job_id: Annotated[str, Field(description="The LAVA job ID")],
    expected: Annotated[
        str | None,
        Field(description="Expected build IDs or versions, e.g. a kernel version"),
    ] = None,
) -> str:
    """Check the job really booted the build it claims to. This catches passes from
    stale images."""
    identities = f"{expected}, " if expected else ""
    return _render(f"""\
Check that LAVA job {job_id} ran the intended build.
1. Collect the expected identities: {identities}the artifact URLs in \
`get_job_definition`, and the build IDs in `get_job` metadata.
2. From `get_job_logs`, extract what each stage actually printed: firmware or \
bootloader version and build-date banners, the U-Boot/UEFI version, \
`Linux version …`, the os-release or image version (if a test prints it), and any \
checksums the deploy logs.
3. Lay them out in a table (stage, expected, seen, log line) and mark each as match, \
mismatch or not printed.
4. Flag a stage that shows an older build date than the artifact, or the same banner \
as a previous job that used different artifacts. Those mean the flash didn't take \
effect or a partition wasn't written.
""")


_TITLES = {
    "triage_job": "Triage a failed job",
    "compare_jobs": "Compare a good and a bad job",
    "board_health": "Check a board's health",
    "lab_health": "Summarise lab health",
    "choose_boot_template": "Choose a boot template",
    "board_session": "Open a board session",
    "verify_build": "Verify a job booted the intended build",
}


def register_prompts(mcp: Any, sessions: bool) -> None:
    """Register the prompts on ``mcp``; board_session only when sessions are offered."""
    prompts = [
        triage_job,
        compare_jobs,
        board_health,
        lab_health,
        choose_boot_template,
        verify_build,
    ]
    if sessions:
        prompts.append(board_session)
    for fn in prompts:
        mcp.prompt(title=_TITLES[fn.__name__])(fn)
