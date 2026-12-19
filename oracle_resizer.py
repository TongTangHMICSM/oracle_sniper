"""
Retry changing the shape of an EXISTING Oracle Cloud instance until the
requested OCPU/memory configuration is accepted.

This is a companion to oracle_sniper.py. It does not create or terminate an
instance, and it never logs OCIDs, IP addresses, or other identifying details.

Environment:
  Required OCI settings:
    OCI_USER_OCID, OCI_TENANCY_OCID, OCI_FINGERPRINT, OCI_PRIVATE_KEY
    OCI_REGION (default: ap-mumbai-1)
    OCI_KEY_PASSPHRASE (only if the API key is encrypted)

  Which instance:
    OCI_INSTANCE_OCID  Pin an exact instance. Recommended.
    DISPLAY_NAME       Used to find the instance if OCI_INSTANCE_OCID is empty
                       (default: free-arm-server)
    OCI_COMPARTMENT_OCID  Compartment used for display-name lookup
                          (default: tenancy OCID)

  Target:
    SHAPE              Target shape (default: VM.Standard.A1.Flex)
    TARGET_OCPUS       Target OCPUs (default: 2)
    TARGET_MEMORY_GBS  Target memory in GB (default: 12)

  Retry policy:
    RUN_MINUTES            How long one workflow run keeps retrying (default: 25)
    RETRY_INTERVAL_SECONDS Delay between retries (default: 60)

The OCI SDK's built-in retry is disabled for the update call. This script
controls retries itself so it can distinguish "out of host capacity" (retry)
from configuration/limit errors (stop). Non-429 attempts are spaced at least
RETRY_INTERVAL_SECONDS apart; 429 responses use three times that interval.
"""

import os
import re
import sys
import time

import oci


IN_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"

# Keep the same redaction rules as oracle_sniper.py: logs are public.
_REDACT_PATTERNS = [
    (re.compile(r"ocid1\.[A-Za-z0-9._-]+"), "ocid1.***"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "x.x.x.x"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    (re.compile(r"\b[A-Za-z0-9]{4}:[A-Z]{2}-[A-Z]+-\d-(AD-\d)\b"), r"****:\1"),
    (re.compile(r"(?:[0-9a-f]{2}:){15}[0-9a-f]{2}", re.I), "**:**"),
    (re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----"), "[private key]"),
    (re.compile(r"https?://\S+"), "[url]"),
]


def redact(text):
    text = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask(value):
    """Ask GitHub to mask a runtime value in the public log."""
    if IN_GITHUB and value:
        print(f"::add-mask::{value}", flush=True)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {redact(msg)}", flush=True)


def fail(msg):
    log(f"ERROR: {msg}")
    sys.exit(1)


def describe_error(err):
    return redact(f"HTTP {err.status} {err.code}: {err.message}")


def env(name, default=None):
    value = os.environ.get(name, "").strip()
    return value if value else default


def env_float(name, default):
    raw = env(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        fail(f"{name} must be a number, got {raw!r}")
    if value <= 0:
        fail(f"{name} must be greater than zero")
    return value


def set_github_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


TENANCY = env("OCI_TENANCY_OCID")
OCID = env("OCI_USER_OCID")
FINGERPRINT = env("OCI_FINGERPRINT")
PRIVATE_KEY = env("OCI_PRIVATE_KEY")

for _name, _value in (
    ("OCI_USER_OCID", OCID),
    ("OCI_TENANCY_OCID", TENANCY),
    ("OCI_FINGERPRINT", FINGERPRINT),
    ("OCI_PRIVATE_KEY", PRIVATE_KEY),
):
    if not _value:
        fail(f"Missing required setting: {_name}")

OCI_CONFIG = {
    "user": OCID,
    "tenancy": TENANCY,
    "fingerprint": FINGERPRINT,
    "key_content": PRIVATE_KEY,
    "region": env("OCI_REGION", "ap-mumbai-1"),
}
if env("OCI_KEY_PASSPHRASE"):
    OCI_CONFIG["pass_phrase"] = env("OCI_KEY_PASSPHRASE")

PINNED_INSTANCE_OCID = env("OCI_INSTANCE_OCID")
COMPARTMENT = env("OCI_COMPARTMENT_OCID", TENANCY)
DISPLAY_NAME = env("DISPLAY_NAME", "free-arm-server")

TARGET_SHAPE = env("SHAPE", "VM.Standard.A1.Flex")
TARGET_OCPUS = env_float("TARGET_OCPUS", 2.0)
TARGET_MEMORY_GBS = env_float("TARGET_MEMORY_GBS", 12.0)

RUN_MINUTES = env_float("RUN_MINUTES", 25.0)
RETRY_INTERVAL = int(env_float("RETRY_INTERVAL_SECONDS", 60.0))

NO_RETRY = oci.retry.NoneRetryStrategy()


def is_capacity_error(err):
    return "capacity" in f"{err.code} {err.message}".lower()


def spec(instance):
    shape_config = getattr(instance, "shape_config", None)
    if shape_config is None:
        return instance.shape
    return (
        f"{instance.shape} "
        f"{float(shape_config.ocpus):g} OCPU/{float(shape_config.memory_in_gbs):g} GB"
    )


def target_matches(instance):
    shape_config = getattr(instance, "shape_config", None)
    if instance.shape != TARGET_SHAPE or shape_config is None:
        return False
    return (
        abs(float(shape_config.ocpus) - TARGET_OCPUS) < 1e-6
        and abs(float(shape_config.memory_in_gbs) - TARGET_MEMORY_GBS) < 1e-6
    )


def find_instance(compute):
    if PINNED_INSTANCE_OCID:
        instance = compute.get_instance(PINNED_INSTANCE_OCID).data
    else:
        instances = oci.pagination.list_call_get_all_results(
            compute.list_instances,
            compartment_id=COMPARTMENT,
            display_name=DISPLAY_NAME,
        ).data
        instances = [
            item
            for item in instances
            if item.lifecycle_state not in ("TERMINATED", "TERMINATING")
        ]
        if not instances:
            fail(
                f"No active instance named {DISPLAY_NAME!r} found. "
                "Set OCI_INSTANCE_OCID or check DISPLAY_NAME / compartment."
            )
        instance = instances[0]
    if instance.lifecycle_state in ("TERMINATED", "TERMINATING"):
        fail("The selected instance is already terminated or terminating.")
    mask(instance.id)
    return instance


def wait_until_running_with_target(compute, timeout_seconds=540):
    """Wait for an accepted resize to finish.

    If the resize leaves the instance STOPPED, request START and keep
    retrying that action if capacity is temporarily unavailable.
    """
    end = time.time() + timeout_seconds
    last_state = None
    last_spec = None
    start_requested = False

    while time.time() < end:
        pause = 10
        instance = compute.get_instance(PINNED_INSTANCE_OCID).data
        current_state = instance.lifecycle_state
        current_spec = spec(instance)

        if current_state != last_state or current_spec != last_spec:
            log(f"Instance {current_state}: {current_spec}")
            last_state, last_spec = current_state, current_spec

        if current_state in ("TERMINATED", "TERMINATING"):
            fail("The instance was terminated while waiting for the resize.")

        if target_matches(instance) and current_state == "RUNNING":
            return instance

        if current_state == "STOPPED":
            if target_matches(instance) and not start_requested:
                try:
                    compute.instance_action(
                        PINNED_INSTANCE_OCID, "START", retry_strategy=NO_RETRY
                    )
                    log("Instance is STOPPED after the resize; START requested.")
                    start_requested = True
                except oci.exceptions.ServiceError as err:
                    if is_capacity_error(err):
                        log("START: out of capacity; will retry.")
                        pause = RETRY_INTERVAL
                    elif err.status == 429:
                        log("START: rate limited (429); backing off.")
                        pause = RETRY_INTERVAL * 3
                    else:
                        raise
        else:
            start_requested = False

        time.sleep(pause)

    fail("Timed out waiting for the instance to become RUNNING at the target shape.")


def run():
    global PINNED_INSTANCE_OCID

    if not TARGET_SHAPE.endswith(".Flex"):
        fail("TARGET shape must be a flexible shape such as VM.Standard.A1.Flex.")

    compute = oci.core.ComputeClient(OCI_CONFIG)
    instance = find_instance(compute)
    PINNED_INSTANCE_OCID = instance.id

    target_text = f"{TARGET_SHAPE} {TARGET_OCPUS:g} OCPU/{TARGET_MEMORY_GBS:g} GB"
    log(f"Instance {instance.lifecycle_state}: {spec(instance)}")
    log(f"Target: {target_text}")

    if target_matches(instance):
        log("SUCCESS: instance already has the target shape configuration.")
        set_github_output("done", "true")
        return

    deadline = time.time() + RUN_MINUTES * 60
    attempt = 0

    while True:
        attempt += 1
        wait = RETRY_INTERVAL

        # Re-read each time in case someone changed it outside the workflow.
        instance = compute.get_instance(PINNED_INSTANCE_OCID).data
        if target_matches(instance):
            log("SUCCESS: instance now has the target shape configuration.")
            set_github_output("done", "true")
            return
        if instance.lifecycle_state in ("TERMINATED", "TERMINATING"):
            fail("The instance was terminated.")

        details = oci.core.models.UpdateInstanceDetails(
            shape=TARGET_SHAPE,
            shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
                ocpus=TARGET_OCPUS,
                memory_in_gbs=TARGET_MEMORY_GBS,
            ),
        )

        try:
            compute.update_instance(
                PINNED_INSTANCE_OCID, details, retry_strategy=NO_RETRY
            )
        except oci.exceptions.ServiceError as err:
            if is_capacity_error(err):
                log(f"#{attempt} {target_text}: out of capacity while resizing")
            elif err.status == 429:
                log(f"#{attempt} rate limited (429) - backing off")
                wait = RETRY_INTERVAL * 3
            elif err.code in ("LimitExceeded", "QuotaExceeded") or "limit" in (
                err.message or ""
            ).lower():
                fail(
                    f"Service limit refused the target {target_text}: "
                    f"{describe_error(err)}"
                )
            else:
                raise
        else:
            log("Resize request accepted. Waiting for the instance to return RUNNING...")
            final = wait_until_running_with_target(compute)
            log(
                f"SUCCESS: instance resized to {spec(final)} "
                f"and is {final.lifecycle_state}."
            )
            set_github_output("done", "true")
            return

        if time.time() + wait > deadline:
            log(
                f"No capacity for resize this run ({attempt} attempt(s)). "
                "The next run will retry."
            )
            return
        time.sleep(wait)


def main():
    # Never let a raw traceback containing OCI resource details reach the log.
    try:
        run()
    except oci.exceptions.ServiceError as err:
        hint = ""
        if err.status in (401, 404):
            hint = (
                " (check OCI credentials and OCI_INSTANCE_OCID; also confirm the "
                "API key may update this instance and that it is in the configured region)"
            )
        fail(describe_error(err) + hint)
    except oci.exceptions.InvalidConfig as err:
        fields = err.args[0] if err.args and isinstance(err.args[0], dict) else {}
        fail(
            "Invalid OCI config, check these secrets: "
            f"{', '.join(fields) or 'unknown'}"
        )
    except Exception as err:
        fail(f"{type(err).__name__}: {err}")


if __name__ == "__main__":
    main()
