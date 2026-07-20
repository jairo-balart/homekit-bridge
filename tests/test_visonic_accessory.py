from __future__ import annotations

import logging
import os
import shutil
import tempfile
from types import SimpleNamespace

import pytest
from hbridge import _compat

_compat.apply()

from hbridge.plugins.visonic_alarm import (  # noqa: E402
    _DEFAULT_TRIGGERED_TOKENS,
    FAULT_GENERAL,
    FAULT_NONE,
    HK_AWAY,
    HK_DISARMED,
    HK_NIGHT,
    HK_STAY,
    HK_TRIGGERED,
    FatalVisonicError,
    VisonicAlarmAccessory,
)
from pyhap.accessory_driver import AccessoryDriver  # noqa: E402

from tests.conftest import (  # noqa: E402
    FakeChar,
    FakeLoop,
    FakePartition,
    FakeProcess,
    FakeStatus,
)


class FakeClient:
    def __init__(self, status=None, processes=None):
        self.status = status or FakeStatus()
        self.processes = processes if processes is not None else [FakeProcess()]
        self.commands = []
        self.stop_event = None

    def set_stop_event(self, stop):
        self.stop_event = stop

    def get_status(self):
        return self.status

    def get_process_status(self, token):
        return self.processes

    def arm_home(self):
        self.commands.append("arm_home")
        return "tok"

    def arm_away(self):
        self.commands.append("arm_away")
        return "tok"

    def disarm(self):
        self.commands.append("disarm")
        return "tok"

    def reset(self):
        pass

    def close(self):
        pass


@pytest.fixture(scope="module")
def driver():
    tmpdir = tempfile.mkdtemp(prefix="hbridge-test-")
    drv = AccessoryDriver(port=0, persist_file=os.path.join(tmpdir, "accessory.state"))
    yield drv
    drv.loop.close()
    shutil.rmtree(tmpdir, ignore_errors=True)


def make_accessory(driver, client, partition=-1, night_arm="home", **kwargs):
    acc = VisonicAlarmAccessory(
        driver=driver,
        name="Alarm",
        client=client,
        poll_interval=15,
        night_arm=night_arm,
        partition=partition,
        triggered_tokens=set(_DEFAULT_TRIGGERED_TOKENS),
        logger=logging.getLogger("t"),
        serial="SER",
        firmware="0.1.0",
        **kwargs,
    )
    # Swap real HAP chars / loop for deterministic, synchronous fakes.
    acc.char_current = FakeChar(HK_DISARMED)
    acc.char_target = FakeChar(HK_DISARMED)
    acc.char_fault = FakeChar(FAULT_GENERAL)
    acc.driver = SimpleNamespace(loop=FakeLoop())
    return acc


def test_refresh_updates_current_and_clears_fault(driver):
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="AWAY")]))
    acc = make_accessory(driver, client)
    acc._refresh()
    assert acc.char_current.value == HK_AWAY
    assert acc.char_target.value == HK_AWAY
    assert acc.char_fault.value == FAULT_NONE


def test_refresh_not_connected_sets_fault(driver):
    client = FakeClient(FakeStatus(connected=False))
    acc = make_accessory(driver, client)
    acc.char_current.value = HK_STAY
    acc._refresh()
    assert acc.char_fault.value == FAULT_GENERAL
    # Stale state is not silently changed.
    assert acc.char_current.value == HK_STAY


def test_refresh_malformed_connected_sets_fault(driver):
    # The library copies ``connected`` straight from the JSON, so a malformed
    # response could deliver a truthy non-boolean (e.g. the string "false").
    # It must fault rather than being accepted as connected and clearing the tile
    # fault, matching the defensive handling of other malformed scalar fields.
    client = FakeClient(FakeStatus(connected="false"))
    acc = make_accessory(driver, client)
    acc.char_current.value = HK_STAY
    acc._synced = True
    acc._refresh()
    assert acc.char_fault.value == FAULT_GENERAL
    assert acc._synced is False  # topology invalidated, command deferred
    assert acc.char_current.value == HK_STAY  # stale state not published


def test_refresh_unknown_state_sets_fault(driver):
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="MYSTERY")]))
    acc = make_accessory(driver, client)
    acc._refresh()
    assert acc.char_fault.value == FAULT_GENERAL


def test_refresh_missing_partition_sets_fault(driver):
    client = FakeClient(FakeStatus(partitions=[FakePartition(id=1)]))
    acc = make_accessory(driver, client, partition=9)
    acc._refresh()
    assert acc.char_fault.value == FAULT_GENERAL


def test_revert_target_falls_back_to_previous_when_triggered(driver):
    # SecuritySystemTargetState only accepts 0-3; when the panel is TRIGGERED (4)
    # a revert must fall back to the previous valid target (the armed state the
    # system was in) rather than pushing 4 (which pyhap rejects) or leaving the
    # tile stuck on the failed request.
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc._current_hk = HK_TRIGGERED
    acc._prev_target_hk = HK_AWAY  # the system was armed away before the command
    acc.char_target.value = HK_DISARMED  # the (failed) request currently displayed
    acc._revert_target()
    assert acc.char_target.value == HK_AWAY  # reverted to the previous valid target


def test_revert_target_skips_when_newer_command_queued(driver):
    # If a newer HomeKit command is already queued when a stale command fails,
    # reverting to the current state would stomp the target the user just set and
    # leave the displayed target wrong until the worker applies the replacement.
    # The revert must be skipped, mirroring the supersede guard in
    # ``_confirm_command``.
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc._current_hk = HK_DISARMED
    acc.char_target.value = HK_NIGHT  # the value the user just requested
    acc._command_event.set()  # a newer command is already queued
    acc._revert_target()
    assert acc.char_target.value == HK_NIGHT  # not reverted to DISARMED
    assert acc._pending_target is None  # pending guard still cleared


def test_advertises_disarmed_before_first_poll(driver):
    # Before the first successful poll the accessory must advertise "disarmed",
    # not the HAP default of 0 ("stay/home"), which would misrepresent an
    # unknown panel as armed.
    client = FakeClient()
    acc = VisonicAlarmAccessory(
        driver=driver,
        name="Alarm",
        client=client,
        poll_interval=15,
        night_arm="home",
        partition=-1,
        triggered_tokens=set(_DEFAULT_TRIGGERED_TOKENS),
        logger=logging.getLogger("t"),
        serial="SER",
        firmware="0.1.0",
    )
    assert acc.char_current.value == HK_DISARMED
    assert acc.char_target.value == HK_DISARMED


def test_transitional_state_does_not_change_current(driver):
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="EXIT_DELAY")]))
    acc = make_accessory(driver, client)
    acc.char_current.value = HK_DISARMED
    acc._refresh()
    assert acc.char_current.value == HK_DISARMED
    assert acc.char_fault.value == FAULT_NONE


def test_apply_target_success_no_revert(driver):
    client = FakeClient(processes=[FakeProcess(status="succeeded")])
    acc = make_accessory(driver, client)
    acc._apply_target(HK_AWAY)
    assert client.commands == ["arm_away"]
    assert acc._pending_target == HK_AWAY  # awaiting panel confirmation via poll
    # The accepted target is (re-)published onto the characteristic so a stale
    # poll closure cannot leave the tile out of sync; it is not reverted.
    assert acc.char_target.value == HK_AWAY


def test_apply_target_failure_reverts(driver):
    client = FakeClient(processes=[FakeProcess(status="failed", error="rejected")])
    acc = make_accessory(driver, client)
    acc._synced = True
    acc.char_current.value = HK_DISARMED
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)
    assert acc._pending_target is None
    assert acc.char_target.value == HK_DISARMED  # reverted to actual current


def test_apply_target_malformed_process_status_reverts(driver):
    # A malformed (non-string) process status from the cloud must not crash the
    # confirmation loop; it is treated as unconfirmed so the tile reverts to the
    # real state instead of leaving the rejected request latched.
    client = FakeClient(processes=[FakeProcess(status=123, error="")])
    acc = make_accessory(driver, client)
    acc._synced = True
    acc.char_current.value = HK_DISARMED
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)
    assert acc._pending_target is None
    assert acc.char_target.value == HK_DISARMED  # reverted, no AttributeError


def test_apply_target_failure_reverts_to_previous_when_triggered(driver):
    # The panel is TRIGGERED (4, invalid as a target) and a command fails: the
    # tile must revert to the previous armed target rather than getting stuck on
    # the failed request or attempting to push the invalid TRIGGERED value.
    client = FakeClient(processes=[FakeProcess(status="failed", error="rejected")])
    # Pinned partition: topology is unambiguous, so a synced accessory issues the
    # command directly (the always-re-poll safeguard only applies to partition=-1).
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_TRIGGERED
    acc._target_hk = HK_AWAY  # the system is currently armed away
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_DISARMED)  # user tries to disarm; the command fails
    assert acc._prev_target_hk == HK_AWAY
    assert acc.char_target.value == HK_AWAY  # reverted to the previous armed target


def test_pending_target_not_overwritten_by_stale_poll(driver):
    # User arms AWAY; command confirmed, pending target = AWAY.
    client = FakeClient(processes=[FakeProcess(status="succeeded")])
    acc = make_accessory(driver, client)
    # HomeKit sets the target before the worker applies the command.
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)
    assert acc._pending_target == HK_AWAY
    # A poll still shows the OLD state (DISARM) — must not revert the target.
    client.status = FakeStatus(partitions=[FakePartition(state="DISARM")])
    acc._refresh()
    assert acc.char_target.value == HK_AWAY  # user's AWAY intent preserved
    assert acc._pending_target == HK_AWAY
    # Once the panel reflects AWAY, pending clears.
    client.status = FakeStatus(partitions=[FakePartition(state="AWAY")])
    acc._refresh()
    assert acc._pending_target is None
    assert acc.char_current.value == HK_AWAY


def test_command_coalescing(driver):
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._on_target_set(HK_AWAY)
    acc._on_target_set(HK_STAY)
    acc._on_target_set(HK_DISARMED)
    assert acc._take_command() == HK_DISARMED
    assert acc._take_command() is None


def test_target_set_reverts_when_worker_failed(driver):
    # Once the worker has stopped on a fatal error nothing will ever consume a
    # command, so a HomeKit write must not be queued (that would leave the tile
    # advertising a state the panel will never reach). It must revert the target
    # to the last known state instead.
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc._current_hk = HK_AWAY  # the real, last-known panel state
    acc._worker_failed = True
    acc.char_target.value = HK_DISARMED  # the (doomed) request pyhap just applied
    acc._on_target_set(HK_DISARMED)
    assert acc.char_target.value == HK_AWAY  # reverted to the real state
    assert acc._take_command() is None  # nothing queued for the dead worker


def test_fail_worker_discards_queued_command_and_reverts(driver):
    # A HomeKit write that queued a command in the instant before the worker
    # latched its terminal fault must not be left for the dead worker to (never)
    # consume. _fail_worker discards it and reconciles the tile to the real state,
    # closing the check-then-enqueue race with _on_target_set.
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc._current_hk = HK_AWAY  # the real, last-known panel state
    acc.char_target.value = HK_DISARMED  # a doomed request pyhap already applied
    acc._on_target_set(HK_DISARMED)  # queued while the worker was still alive
    assert acc._command_event.is_set()

    acc._fail_worker()

    assert acc._worker_failed is True
    assert acc._take_command() is None  # queued command discarded, not orphaned
    assert not acc._command_event.is_set()
    assert acc.char_target.value == HK_AWAY  # tile reconciled to the real state


def test_external_change_syncs_target(driver):
    # No pending command: an external disarm should move the target too.
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client)
    acc.char_current.value = HK_AWAY
    acc.char_target.value = HK_AWAY
    acc._refresh()
    assert acc.char_current.value == HK_DISARMED
    assert acc.char_target.value == HK_DISARMED


def test_night_target_survives_physical_home_state(driver):
    # night_arm=home: NIGHT physically arms HOME. When the panel settles on
    # HOME the pending guard must clear yet keep the user's NIGHT target intact.
    client = FakeClient(processes=[FakeProcess(status="succeeded")])
    acc = make_accessory(driver, client, night_arm="home")
    acc.char_target.value = HK_NIGHT
    acc._apply_target(HK_NIGHT)
    assert client.commands == ["arm_home"]
    assert acc._pending_target == HK_NIGHT
    client.status = FakeStatus(partitions=[FakePartition(state="HOME")])
    acc._refresh()
    assert acc._pending_target is None
    assert acc.char_current.value == HK_STAY
    assert acc.char_target.value == HK_NIGHT  # NIGHT intent preserved


def test_night_away_maps_to_arm_away(driver):
    client = FakeClient(processes=[FakeProcess(status="succeeded")])
    acc = make_accessory(driver, client, night_arm="away")
    acc._apply_target(HK_NIGHT)
    assert client.commands == ["arm_away"]
    assert acc._expected_physical_state(HK_NIGHT) == HK_AWAY


def test_night_target_survives_second_poll_after_pending_clears(driver):
    # Regression (H1): once the NIGHT command confirmed and the pending guard
    # cleared, a *subsequent* poll settling on the physical HOME state must not
    # overwrite the user's NIGHT target back to HOME.
    client = FakeClient(processes=[FakeProcess(status="succeeded")])
    acc = make_accessory(driver, client, night_arm="home")
    acc.char_target.value = HK_NIGHT
    acc._apply_target(HK_NIGHT)
    client.status = FakeStatus(partitions=[FakePartition(state="HOME")])
    acc._refresh()  # clears pending, keeps NIGHT
    assert acc._pending_target is None
    acc._refresh()  # no pending: must still preserve NIGHT
    assert acc.char_target.value == HK_NIGHT
    assert acc.char_current.value == HK_STAY


def test_command_before_first_poll_refused_on_multi_partition(driver):
    # A command queued before the worker's first poll must still trigger a
    # topology check; on a multi-partition panel it must be refused rather than
    # blindly commanding every partition with partition=-1.
    status = FakeStatus(
        partitions=[FakePartition(id=1, state="AWAY"), FakePartition(id=2)]
    )
    client = FakeClient(status)
    acc = make_accessory(driver, client, partition=-1)
    acc.char_target.value = HK_AWAY  # mirror what pyhap set from the request
    assert acc._synced is False
    acc._apply_target(HK_AWAY)
    assert client.commands == []
    assert acc._pending_target is None
    # The tile must not stay stuck on the unhonoured request; it is reverted to a
    # safe default since no real panel state can ever be known while blocked.
    assert acc.char_target.value == HK_DISARMED


def test_disconnected_refresh_invalidates_topology_sync(driver):
    # Regression: a refresh that returns before _select_partition (here the panel
    # reports it is disconnected while it has grown from one to two partitions)
    # must drop _synced. Otherwise a later partition=-1 command would slip through
    # on the stale single-partition topology and silently arm/disarm EVERY
    # partition instead of being refused/deferred.
    class _SeqClient(FakeClient):
        def __init__(self, statuses):
            super().__init__()
            self._statuses = statuses

        def get_status(self):
            return self._statuses.pop(0)

    statuses = [
        FakeStatus(connected=True, partitions=[FakePartition(id=1, state="DISARM")]),
        FakeStatus(
            connected=False,
            partitions=[FakePartition(id=1), FakePartition(id=2)],
        ),
    ]
    client = _SeqClient(statuses)
    acc = make_accessory(driver, client, partition=-1)

    acc._refresh()  # single-partition success -> synced, not blocked
    assert acc._synced is True
    assert acc._multi_partition_blocked is False

    acc._refresh()  # disconnected; topology this cycle is unknown
    assert acc._synced is False  # the stale single-partition topology is dropped

    # A command must not be issued on the unconfirmed topology. With the panel
    # still unreachable, _apply_target's own poll cannot confirm it either, so the
    # target is deferred (and replayed on the next successful sync) rather than
    # blindly commanding all partitions.
    statuses.append(
        FakeStatus(
            connected=False, partitions=[FakePartition(id=1), FakePartition(id=2)]
        )
    )
    acc._apply_target(HK_AWAY)
    assert client.commands == []
    assert acc._deferred_target == HK_AWAY


def test_deferred_target_reasserts_tile(driver):
    # While the panel is unreachable a target is deferred (not issued). The tile
    # must still be re-asserted to the requested value so a stale queued poll
    # callback cannot leave the Home app on an old state; the worker-owned mirror
    # (_target_hk, the last *applied* target) stays put so _prev_target_hk keeps
    # the true previous target for a later TRIGGERED-aware revert.
    client = FakeClient()

    def _boom():
        raise RuntimeError("panel unreachable")

    client.get_status = _boom
    acc = make_accessory(driver, client, partition=1)
    acc._target_hk = HK_DISARMED
    acc.char_target.value = HK_STAY  # a stale value sitting on the tile
    acc._apply_target(HK_AWAY)
    assert acc._synced is False
    assert acc._deferred_target == HK_AWAY
    assert acc.char_target.value == HK_AWAY  # tile re-asserted to the request
    assert acc._target_hk == HK_DISARMED  # applied-target mirror unchanged
    assert client.commands == []  # nothing issued while unreachable


def test_topology_regrowth_between_polls_refused(driver):
    # Sonnet-16 High: a successful single-partition poll caches _synced=True. If the
    # panel then grows a second partition BEFORE the next scheduled poll (which for
    # partition=-1 may be up to poll_interval away), a -1 command must re-confirm
    # topology at command time and be refused -- not sent to the cloud on the cached
    # single-partition view (which would arm/disarm EVERY partition).
    status = FakeStatus(partitions=[FakePartition(id=1, state="DISARM")])
    client = FakeClient(status)
    acc = make_accessory(driver, client, partition=-1)

    acc._refresh()  # single-partition success -> synced, not blocked
    assert acc._synced is True
    assert acc._multi_partition_blocked is False

    # Panel grows a second partition before the next scheduled poll.
    client.status = FakeStatus(partitions=[FakePartition(id=1), FakePartition(id=2)])
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)

    # The command re-polls (partition == -1), sees the ambiguous topology and is
    # refused rather than issued against the stale single-partition view.
    assert client.commands == []
    assert acc._multi_partition_blocked is True
    assert acc.char_target.value == HK_DISARMED


def test_stale_block_cleared_on_disconnect_defers_not_discards(driver):
    # GPT-16: after observing a multi-partition panel (_multi_partition_blocked=True)
    # a disconnected poll must clear the stale block so a queued command is deferred
    # (and replayed on recovery), not discarded outright. Here the panel recovers as
    # a single partition and the deferred command is finally issued.
    class _SeqClient(FakeClient):
        def __init__(self, statuses):
            super().__init__()
            self._statuses = statuses

        def get_status(self):
            return self._statuses.pop(0)

    statuses = [
        FakeStatus(partitions=[FakePartition(id=1), FakePartition(id=2)]),  # multi
        FakeStatus(connected=False, partitions=[]),  # offline (apply_target poll)
    ]
    client = _SeqClient(statuses)
    acc = make_accessory(driver, client, partition=-1)

    acc._refresh()  # multi-partition -> blocked, not synced
    assert acc._multi_partition_blocked is True
    assert acc._synced is False

    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)  # offline poll clears the stale block -> defer
    assert client.commands == []
    assert acc._deferred_target == HK_AWAY

    # Panel recovers as a single partition: the deferred command is replayed+issued.
    statuses.append(FakeStatus(partitions=[FakePartition(id=1, state="DISARM")]))
    statuses.append(FakeStatus(partitions=[FakePartition(id=1, state="DISARM")]))
    acc._refresh()  # reconcile replays the deferred target
    assert acc._deferred_target is None
    assert "arm_away" in client.commands


def test_multi_partition_refresh_no_spurious_warning(driver, caplog):
    # A multi-partition block already logs (once) why commands are refused; the
    # per-poll refresh must not additionally claim the panel reported no
    # partitions (it reported two).
    status = FakeStatus(
        partitions=[FakePartition(id=1, state="DISARM"), FakePartition(id=2)]
    )
    client = FakeClient(status)
    acc = make_accessory(driver, client, partition=-1)
    with caplog.at_level(logging.WARNING):
        acc._refresh()
    assert "no partitions" not in caplog.text


def test_missing_partition_logs_once_not_every_poll(driver, caplog):
    # A pinned partition id that is absent from the panel is a persistent
    # misconfiguration; _refresh must log it once (on transition) rather than on
    # every poll, matching the anti-spam latches for unmapped states and the
    # multi-partition block.
    status = FakeStatus(partitions=[FakePartition(id=1), FakePartition(id=2)])
    client = FakeClient(status)
    acc = make_accessory(driver, client, partition=5)
    with caplog.at_level(logging.ERROR):
        acc._refresh()
        acc._refresh()
        acc._refresh()
    errors = [r for r in caplog.records if "not found on the panel" in r.getMessage()]
    assert len(errors) == 1


def test_no_partitions_logs_once_not_every_poll(driver, caplog):
    # A panel that reports no partitions is likewise persistent, so the
    # "no partitions" warning must be emitted once rather than on every poll.
    status = FakeStatus(partitions=[])
    client = FakeClient(status)
    acc = make_accessory(driver, client, partition=-1)
    with caplog.at_level(logging.WARNING):
        acc._refresh()
        acc._refresh()
        acc._refresh()
    warnings = [r for r in caplog.records if "no partitions" in r.getMessage()]
    assert len(warnings) == 1


def test_missing_partition_relogs_after_recovery(driver, caplog):
    # After the pinned partition reappears (recovery) and then goes missing again,
    # the error is logged afresh instead of being suppressed by the stale latch.
    present = FakeStatus(partitions=[FakePartition(id=5)])
    missing = FakeStatus(partitions=[FakePartition(id=1)])
    client = FakeClient(missing)
    acc = make_accessory(driver, client, partition=5)
    with caplog.at_level(logging.ERROR):
        acc._refresh()  # missing -> logs once
        client.status = present
        acc._refresh()  # recovery -> clears the latch
        client.status = missing
        acc._refresh()  # missing again -> logs again
    errors = [r for r in caplog.records if "not found on the panel" in r.getMessage()]
    assert len(errors) == 2


def test_refresh_generic_error_faults_and_invalidates_sync(driver):
    # A generic error reading the panel state (the cloud returning garbage mid-poll)
    # faults the accessory and drops both topology-confirmation flags so a later
    # command re-establishes the topology instead of trusting a stale view.
    client = FakeClient()
    acc = make_accessory(driver, client, partition=-1)
    acc._synced = True
    acc._multi_partition_blocked = True

    def _boom():
        raise RuntimeError("cloud returned garbage")

    client.get_status = _boom
    acc._refresh()
    assert acc._synced is False
    assert acc._multi_partition_blocked is False
    assert acc.char_fault.value == FAULT_GENERAL


def test_confirm_command_handles_status_poll_error(driver):
    # A flaky get_process_status call must not escape _confirm_command; it is
    # logged and the poll backs off (and here, with a stop requested during the
    # backoff, the command is reported unconfirmed rather than raising).
    client = FakeClient()
    acc = make_accessory(driver, client, partition=1)
    calls = []

    def _boom(token):
        calls.append(token)
        acc._stop.set()  # make the post-error backoff wait return immediately
        raise RuntimeError("flaky process status")

    client.get_process_status = _boom
    assert acc._confirm_command("tok", timeout=5.0) is False
    assert calls == ["tok"]


def test_worker_reconnects_and_invalidates_topology_on_error(driver, monkeypatch):
    # An unexpected error escaping _refresh drives the worker's reconnect branch:
    # it faults, resets the client, clears the topology-confirmation flags and
    # reconnects. The second connect ends the loop so the test does not block.
    # (_refresh swallows read errors itself, so we inject an escaping error here.)
    class _ReconnectClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.connects = 0

        def connect(self):
            self.connects += 1
            if self.connects >= 2:
                self.stop_event.set()  # end the worker once it has reconnected

    client = _ReconnectClient()
    acc = make_accessory(driver, client, partition=-1)
    acc._synced = True
    acc._multi_partition_blocked = True

    def _boom(*_args, **_kwargs):
        raise RuntimeError("post-connect failure")

    monkeypatch.setattr(acc, "_refresh", _boom)
    acc._worker()

    assert client.connects == 2  # initial connect + one reconnect
    assert acc._synced is False
    assert acc._multi_partition_blocked is False
    assert acc.char_fault.value == FAULT_GENERAL


def test_set_char_noop_when_loop_closed(driver):
    # During shutdown the event loop may already be closed; mutating a
    # characteristic then must be a silent no-op rather than raising.
    client = FakeClient()
    acc = make_accessory(driver, client)

    class ClosedLoop(FakeLoop):
        def is_closed(self):
            return True

        def call_soon_threadsafe(self, func, *args):  # pragma: no cover
            raise AssertionError("must not schedule on a closed loop")

    acc.driver = SimpleNamespace(loop=ClosedLoop())
    acc.char_current.value = HK_DISARMED
    acc._set_current(HK_AWAY)
    assert acc.char_current.value == HK_DISARMED  # unchanged
    assert acc._current_hk == HK_AWAY  # mirror still tracked


def test_multi_partition_blocks_reads_and_commands(driver, caplog):
    status = FakeStatus(
        partitions=[FakePartition(id=1, state="AWAY"), FakePartition(id=2)]
    )
    client = FakeClient(status)
    acc = make_accessory(driver, client, partition=-1)
    with caplog.at_level(logging.ERROR):
        acc._refresh()
        acc._refresh()
    errors = [r for r in caplog.records if "'partition' is -1" in r.message]
    assert len(errors) == 1
    # Ambiguous: never advertise a single partition's state as the whole system.
    assert acc.char_current.value != HK_AWAY
    assert acc.char_fault.value == FAULT_GENERAL
    # Commands would arm/disarm every partition, so they are refused entirely.
    acc._apply_target(HK_AWAY)
    assert client.commands == []


def test_confirm_command_custom_success_token(driver):
    client = FakeClient(processes=[FakeProcess(status="ARMED_OK")])
    acc = make_accessory(
        driver,
        client,
        process_success_tokens={"armed_ok"},
        process_failure_tokens={"nope"},
    )
    assert acc._confirm_command("tok") is True


def test_confirm_command_custom_failure_token(driver):
    client = FakeClient(processes=[FakeProcess(status="ABORTED")])
    acc = make_accessory(
        driver,
        client,
        process_success_tokens={"ok"},
        process_failure_tokens={"aborted"},
    )
    assert acc._confirm_command("tok") is False


def test_confirm_command_process_error_fails(driver):
    client = FakeClient(processes=[FakeProcess(status="running", error="boom")])
    acc = make_accessory(driver, client)
    assert acc._confirm_command("tok") is False


def test_confirm_command_stops_on_shutdown(driver):
    client = FakeClient(processes=[FakeProcess(status="running")])
    acc = make_accessory(driver, client)
    acc._stop.set()
    assert acc._confirm_command("tok") is False


def test_confirm_command_ignores_non_matching_process_token(driver):
    # If the cloud ever returns an adjacent/stale process alongside ours, only
    # the process whose token matches the awaited one is evaluated.
    client = FakeClient(
        processes=[
            FakeProcess(status="failed", error="stale", token="other"),
            FakeProcess(status="succeeded", token="tok"),
        ]
    )
    acc = make_accessory(driver, client)
    assert acc._confirm_command("tok") is True


def test_confirm_command_ignores_unrelated_process_and_does_not_confirm(driver):
    # A returned process whose token does not match ours must never confirm this
    # command; the poll loop keeps waiting until the deadline (or shutdown).
    client = FakeClient(processes=[FakeProcess(status="succeeded", token="weird")])
    acc = make_accessory(driver, client)
    orig = client.get_process_status

    def _gp(token):
        acc._stop.set()  # end the poll loop promptly after the first scan
        return orig(token)

    client.get_process_status = _gp
    assert acc._confirm_command("tok", timeout=5) is False


def test_apply_target_republishes_over_stale_closure(driver):
    # A poll-driven closure may have left the characteristic on a stale value; a
    # newly accepted command must re-publish its target so the tile cannot get
    # stuck on the superseded state.
    client = FakeClient(processes=[FakeProcess(status="succeeded")])
    acc = make_accessory(driver, client)
    acc.char_target.value = HK_STAY  # simulate a stale value left by a poll closure
    acc._apply_target(HK_AWAY)
    assert acc.char_target.value == HK_AWAY


def test_apply_target_reverts_on_fatal_before_raising(driver):
    # A fatal command error stops the worker for good; the target must be
    # reverted to the real state first so HomeKit does not indefinitely display a
    # command the panel definitively rejected.
    client = FakeClient()

    def _boom():
        raise FatalVisonicError("invalid user code")

    client.disarm = _boom
    # Pinned partition: unambiguous topology, so a synced accessory commands
    # without re-polling (the always-re-poll safeguard only applies to -1).
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_AWAY
    acc.char_target.value = HK_DISARMED  # the (rejected) request currently displayed
    with pytest.raises(FatalVisonicError):
        acc._apply_target(HK_DISARMED)
    assert acc.char_target.value == HK_AWAY  # reverted to the real current state
    assert acc._pending_target is None


def test_apply_target_reverts_to_disarmed_on_fatal_precommand_refresh(driver):
    # A fatal error during the pre-command topology refresh (before any successful
    # poll) must still revert the tile -- to the safe disarmed default, since no
    # real state is known -- and propagate, rather than leaving HomeKit stuck on
    # the unhonoured request while the worker faults and exits.
    client = FakeClient()

    def _boom():
        raise FatalVisonicError("cloud auth revoked")

    client.get_status = _boom
    acc = make_accessory(driver, client, partition=-1)
    acc._synced = False  # no confirmed panel state yet
    acc.char_target.value = HK_AWAY  # the request currently displayed
    with pytest.raises(FatalVisonicError):
        acc._apply_target(HK_AWAY)
    assert acc.char_target.value == HK_DISARMED  # safe default, not the request
    assert acc._pending_target is None
    assert client.commands == []  # never reached the command


def test_apply_target_reverts_on_fatal_during_confirm(driver):
    # A fatal error while confirming the command (get_process_status) must revert
    # the tile to the real state and propagate, exactly like a fatal issue error --
    # the worker is about to exit and cannot reconcile the tile afterwards.
    client = FakeClient()

    def _boom(token):
        raise FatalVisonicError("session invalidated")

    client.get_process_status = _boom
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_AWAY
    acc.char_target.value = HK_DISARMED  # the in-flight request currently displayed
    with pytest.raises(FatalVisonicError):
        acc._apply_target(HK_DISARMED)
    assert acc.char_target.value == HK_AWAY  # reverted to the real current state
    assert acc._pending_target is None
    assert client.commands == ["disarm"]  # command issued before confirmation failed


def test_apply_target_fatal_reverts_even_when_newer_command_queued(driver):
    # If a newer command is queued in the tiny window before a fatal error, the
    # worker is still about to exit and will never apply that queued command, so
    # the fatal guard must force the revert past the supersede check -- otherwise
    # the tile would stay stuck on a command that can never run.
    client = FakeClient()

    def _boom():
        # A newer HomeKit command arrives mid-flight, just before the fatal error.
        acc._command_event.set()
        raise FatalVisonicError("invalid user code")

    client.disarm = _boom
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_AWAY
    acc.char_target.value = HK_DISARMED  # the (rejected) request currently displayed
    with pytest.raises(FatalVisonicError):
        acc._apply_target(HK_DISARMED)
    assert acc.char_target.value == HK_AWAY  # forced back to the real state
    assert acc._pending_target is None


def test_apply_target_ignores_unsupported_target(driver):
    # A target value outside the supported HomeKit set must be ignored: no
    # command is issued and the displayed target is left on the real state.
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc.char_current.value = HK_DISARMED
    acc.char_target.value = HK_STAY
    acc._apply_target(99)  # not a valid HomeKit target
    assert client.commands == []
    assert acc._pending_target is None
    assert acc.char_target.value == HK_DISARMED


def test_apply_target_null_process_token_faults_and_reverts(driver):
    # A supported command whose cloud response carries a null/empty process token
    # (the library passes JSON ``null`` through as ``None`` without raising) must
    # be treated as unconfirmed -- surface a fault and revert -- not silently
    # accepted as success, matching how other malformed responses are handled.
    client = FakeClient()
    client.disarm = lambda: None  # cloud returned "process_token": null
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_AWAY
    acc.char_target.value = HK_DISARMED  # the unconfirmed request currently shown
    acc._apply_target(HK_DISARMED)
    assert acc.char_target.value == HK_AWAY  # reverted to the real state
    assert acc._pending_target is None
    assert acc.char_fault.value == FAULT_GENERAL  # fault surfaced, not silent success


def test_command_deferred_until_first_successful_poll(driver):
    # Until the panel state (and partition topology) is confirmed by a poll, a
    # command cannot be issued; instead of dropping it, it is deferred and the
    # user's target is left untouched (no fabricated revert).
    client = FakeClient(FakeStatus(connected=False))
    acc = make_accessory(driver, client)
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)
    assert acc._pending_target is None
    assert acc._deferred_target == HK_AWAY  # remembered for retry
    assert client.commands == []  # nothing sent to the panel yet
    assert acc.char_target.value == HK_AWAY  # untouched (never synced)


def test_deferred_command_reissued_on_first_sync(driver):
    # Regression: a command deferred while the panel was unreachable must be
    # issued automatically once the first successful poll confirms the topology,
    # rather than silently vanishing.
    client = FakeClient(
        FakeStatus(connected=False), processes=[FakeProcess(status="succeeded")]
    )
    acc = make_accessory(driver, client)
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)
    assert acc._deferred_target == HK_AWAY
    assert client.commands == []
    # Panel becomes reachable: the deferred AWAY command is now issued.
    client.status = FakeStatus(partitions=[FakePartition(state="DISARM")])
    acc._refresh()
    assert client.commands == ["arm_away"]
    assert acc._deferred_target is None
    assert acc.char_target.value == HK_AWAY


def test_deferred_command_sets_current_before_apply(driver):
    # Regression: on recovery the freshly-read panel state must be reflected on
    # CurrentState *before* the deferred target is issued, so it is not left
    # stale for a whole poll interval (the deferred branch used to return early).
    client = FakeClient(
        FakeStatus(connected=False), processes=[FakeProcess(status="succeeded")]
    )
    acc = make_accessory(driver, client)
    acc.char_current.value = HK_DISARMED
    acc._current_hk = HK_DISARMED
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)
    assert acc._deferred_target == HK_AWAY
    # Panel becomes reachable and reports it is already AWAY.
    client.status = FakeStatus(partitions=[FakePartition(state="AWAY")])
    acc._refresh()
    assert acc.char_current.value == HK_AWAY  # reflected before the deferred apply
    assert client.commands == ["arm_away"]
    assert acc._deferred_target is None


def test_poll_does_not_reconcile_target_when_command_queued(driver):
    # If a fresh HomeKit command is queued (``_command_event`` set) while a poll
    # is in flight, that poll must not reconcile the target back to the panel's
    # older state.
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc._set_target(HK_AWAY)
    acc._command_value = HK_AWAY
    acc._command_event.set()  # a command is queued but not yet applied
    client.status = FakeStatus(partitions=[FakePartition(state="DISARM")])
    acc._refresh()
    assert acc.char_target.value == HK_AWAY  # not snapped back to DISARM
    assert acc.char_current.value == HK_DISARMED  # current still reflects reality


def test_poll_target_dropped_when_intent_generation_advanced(driver):
    # A poll snapshots the target-intent generation before reading the panel. If a
    # HomeKit write bumps the generation before the loop applies the poll's
    # reconciled target, that now-stale target must be dropped instead of snapping
    # the tile off the user's fresh request.
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc.char_target.value = HK_AWAY  # the user's fresh request sitting on the tile
    acc._target_gen = 7  # a HomeKit write advanced the generation after the snapshot
    acc._reconcile_target(HK_DISARMED, intent_gen=6)  # the poll snapshot is stale
    assert acc.char_target.value == HK_AWAY  # stale poll target dropped


def test_poll_target_applied_when_intent_generation_matches(driver):
    # With no intervening HomeKit write, the poll's reconciled target is published
    # (an external panel change is still reflected on the tile).
    client = FakeClient()
    acc = make_accessory(driver, client)
    acc._synced = True
    acc.char_target.value = HK_AWAY
    acc._target_gen = 6
    acc._reconcile_target(HK_DISARMED, intent_gen=6)
    assert acc.char_target.value == HK_DISARMED
    assert acc._target_hk == HK_DISARMED


def test_on_target_set_bumps_intent_generation(driver):
    # Every HomeKit write advances the target-intent generation so a concurrently
    # scheduled poll target update is dropped by its generation guard.
    client = FakeClient()
    acc = make_accessory(driver, client)
    before = acc._target_gen
    acc._on_target_set(HK_AWAY)
    assert acc._target_gen == before + 1


def test_apply_target_skips_stale_command_when_newer_queued(driver):
    # A newer HomeKit command arriving while _apply_target is mid-flight must
    # supersede the older one: the stale value is not sent to the panel.
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client)
    acc._synced = True
    acc._command_event.set()  # a newer command is already queued
    acc._apply_target(HK_AWAY)
    assert client.commands == []  # stale AWAY not issued


class _DeferringLoop:
    """A loop that queues scheduled callbacks so a test can interleave state
    changes between scheduling and execution (the real HAP loop runs them later)."""

    def __init__(self):
        self.pending = []

    def call_soon_threadsafe(self, func, *args):
        self.pending.append((func, args))

    def is_closed(self):
        return False

    def drain(self):
        pending, self.pending = self.pending, []
        for func, args in pending:
            func(*args)


def test_apply_target_publish_dropped_when_superseded_before_loop_runs(driver):
    # Regression: the worker re-publishes the accepted target onto the tile, but
    # that publish is marshalled onto the HAP loop. If a newer HomeKit write lands
    # (its value already on the tile) before the loop runs the older publish, the
    # stale publish must be dropped rather than snapping the tile off the fresh
    # request.
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    loop = _DeferringLoop()
    acc.driver = SimpleNamespace(loop=loop)
    acc._apply_target(HK_AWAY)
    assert client.commands == ["arm_away"]  # command still issued
    # A newer HomeKit write (NIGHT) lands and queues its command before the loop
    # runs the older AWAY publish.
    acc.char_target.value = HK_NIGHT
    acc._command_event.set()
    loop.drain()
    assert acc.char_target.value == HK_NIGHT  # stale AWAY publish dropped


def test_apply_target_publish_applied_when_not_superseded(driver):
    # With no intervening HomeKit command, the deferred publish is applied so the
    # tile reflects the accepted target.
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    loop = _DeferringLoop()
    acc.driver = SimpleNamespace(loop=loop)
    acc.char_target.value = HK_DISARMED
    acc._apply_target(HK_AWAY)
    loop.drain()
    assert acc.char_target.value == HK_AWAY


def test_deferred_publish_dropped_when_superseded_before_loop_runs(driver):
    # The unreachable/deferred path also re-asserts the requested target; the same
    # supersession guard must drop it if a newer command was queued.
    client = FakeClient(FakeStatus(connected=False))
    acc = make_accessory(driver, client, partition=1)
    loop = _DeferringLoop()
    acc.driver = SimpleNamespace(loop=loop)
    acc._apply_target(HK_AWAY)
    assert acc._deferred_target == HK_AWAY
    acc.char_target.value = HK_NIGHT
    acc._command_event.set()
    loop.drain()
    assert acc.char_target.value == HK_NIGHT  # stale deferred AWAY publish dropped


def test_revert_publish_dropped_when_superseded_before_loop_runs(driver):
    # Regression: a failed/superseded command reverts the tile to the confirmed
    # state, but that publish is marshalled onto the HAP loop. If a newer HomeKit
    # write lands (its value already on the tile) before the loop runs the older
    # revert, the stale revert must be dropped rather than snapping the tile off
    # the fresh request. The internal ``_command_event`` fast-path check runs
    # before scheduling and cannot cover the window until the loop applies it.
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_DISARMED
    loop = _DeferringLoop()
    acc.driver = SimpleNamespace(loop=loop)
    acc.char_target.value = HK_AWAY  # the (failed) request currently shown
    acc._revert_target()  # would revert AWAY -> DISARMED
    # A newer HomeKit write (NIGHT) lands and queues its command before the loop
    # runs the older revert publish.
    acc.char_target.value = HK_NIGHT
    acc._command_event.set()
    loop.drain()
    assert acc.char_target.value == HK_NIGHT  # stale revert publish dropped


def test_revert_publish_applied_when_not_superseded(driver):
    # With no intervening HomeKit command, the revert publish is applied so the
    # tile falls back to the confirmed state.
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_DISARMED
    loop = _DeferringLoop()
    acc.driver = SimpleNamespace(loop=loop)
    acc.char_target.value = HK_AWAY
    acc._revert_target()
    loop.drain()
    assert acc.char_target.value == HK_DISARMED


def test_forced_revert_publish_applied_despite_supersede(driver):
    # A fatal-error revert (force=True) must reach the tile even if a newer command
    # was queued after scheduling: the worker is stopping for good, so the queued
    # command will never run and the tile must not stay stuck on the request.
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client, partition=1)
    acc._synced = True
    acc._current_hk = HK_DISARMED
    loop = _DeferringLoop()
    acc.driver = SimpleNamespace(loop=loop)
    acc.char_target.value = HK_AWAY
    acc._revert_target(force=True)
    acc.char_target.value = HK_NIGHT
    acc._command_event.set()
    loop.drain()
    assert acc.char_target.value == HK_DISARMED  # forced revert still applied


def test_deferred_command_discarded_when_newer_queued(driver):
    # A command deferred while unreachable must be dropped (not replayed) if a
    # newer command is queued by the time the panel becomes reachable.
    client = FakeClient(FakeStatus(connected=False))
    acc = make_accessory(driver, client)
    acc.char_target.value = HK_AWAY
    acc._apply_target(HK_AWAY)
    assert acc._deferred_target == HK_AWAY
    # A newer command is queued, then the panel becomes reachable.
    acc._command_value = HK_STAY
    acc._command_event.set()
    client.status = FakeStatus(partitions=[FakePartition(state="DISARM")])
    acc._refresh()
    assert acc._deferred_target is None
    assert client.commands == []  # stale deferred AWAY not replayed


def test_apply_target_superseded_during_topology_refresh(driver):
    # With ``partition: -1`` a command re-confirms the topology first. If a newer
    # HomeKit command is queued during that pre-command refresh, the in-flight
    # target is now stale: no command must be issued for it and no pending target
    # armed, so the worker applies the fresher command on its next iteration.
    # (Regression for the manual repro that guards the supersede-at-refresh path.)
    client = FakeClient(FakeStatus(partitions=[FakePartition(state="DISARM")]))
    acc = make_accessory(driver, client, partition=-1)
    acc._synced = True

    def _refresh_queues_newer_command(*args, **kwargs):
        acc.char_target.value = HK_STAY
        acc._command_event.set()

    acc._refresh = _refresh_queues_newer_command
    acc._apply_target(HK_NIGHT)

    assert client.commands == []  # stale NIGHT command never issued
    assert acc._pending_target is None  # no pending target armed for the stale value


class _ConnectClient(FakeClient):
    def __init__(self, fail_times=0, fatal=False):
        super().__init__()
        self.fail_times = fail_times
        self.fatal = fatal
        self.connect_calls = 0

    def connect(self):
        self.connect_calls += 1
        if self.fatal:
            raise FatalVisonicError("bad credentials")
        if self.connect_calls <= self.fail_times:
            raise RuntimeError("transient")


def test_connect_with_retry_success(driver):
    client = _ConnectClient()
    acc = make_accessory(driver, client)
    assert acc._connect_with_retry() is True
    assert client.connect_calls == 1


def test_connect_with_retry_fatal_stops(driver):
    client = _ConnectClient(fatal=True)
    acc = make_accessory(driver, client)
    assert acc._connect_with_retry() is False
    assert acc.char_fault.value == FAULT_GENERAL
    assert client.connect_calls == 1


def test_connect_with_retry_aborts_on_stop(driver):
    client = _ConnectClient(fail_times=5)
    acc = make_accessory(driver, client)

    # Request stop from within the first failed attempt so the loop makes exactly
    # one attempt, observes the stop during its backoff wait, and aborts instead
    # of retrying forever.
    base_connect = client.connect

    def connect_then_request_stop():
        acc._stop.set()
        return base_connect()

    client.connect = connect_then_request_stop
    assert acc._connect_with_retry() is False
    assert client.connect_calls == 1


def test_worker_returns_when_connect_fails(driver):
    client = _ConnectClient(fatal=True)
    acc = make_accessory(driver, client)
    acc._worker()  # must return promptly without raising
    assert acc.char_fault.value == FAULT_GENERAL


def test_request_stop_skips_close_when_worker_still_running(driver):
    # If the worker does not stop within the join timeout, closing the session
    # here would race its in-flight request; the external close must be skipped
    # (the worker closes its own session from its ``finally`` once it exits).
    closed = []
    client = FakeClient()
    client.close = lambda: closed.append(True)
    acc = make_accessory(driver, client)

    class _StuckThread:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            pass  # simulate a join that times out while the worker keeps running

    acc._thread = _StuckThread()
    acc.request_stop()
    assert closed == []  # session NOT closed while the worker is still alive


def test_request_stop_closes_when_worker_stopped(driver):
    # With no running worker it is safe to close the session immediately.
    closed = []
    client = FakeClient()
    client.close = lambda: closed.append(True)
    acc = make_accessory(driver, client)
    acc.request_stop()
    assert closed == [True]


def test_worker_closes_session_on_exit(driver):
    # The worker owns the client's HTTP session and must close it on every exit
    # path so that a shutdown whose external close was skipped (slow/timed-out
    # join) still reclaims the session once the worker itself returns.
    closed = []
    client = FakeClient()
    client.close = lambda: closed.append(True)
    acc = make_accessory(driver, client)
    acc._stop.set()  # _connect_with_retry returns immediately, exercising finally
    acc._worker()
    assert closed == [True]


def test_run_restart_clears_stale_command_state(driver, monkeypatch):
    # run() is documented as restartable within the same process; a target
    # deferred or in-flight before a previous stop belongs to that finished
    # lifecycle and must not be silently replayed after a restart, so run() drops
    # the stale command/target state (and topology flags) before starting anew.
    import asyncio

    client = FakeClient()
    acc = make_accessory(driver, client, partition=1)
    # Leftover state from a previous lifecycle.
    acc._synced = True
    acc._multi_partition_blocked = True
    acc._multi_partition_warned = True
    acc._deferred_target = HK_AWAY
    acc._pending_target = HK_NIGHT
    acc._pending_deadline = 123.0
    acc._command_value = HK_STAY
    acc._command_event.set()

    monkeypatch.setattr(acc, "_worker", lambda: None)  # don't touch the network
    asyncio.run(acc.run())
    acc._thread.join(timeout=5)

    assert acc._synced is False
    assert acc._multi_partition_blocked is False
    assert acc._multi_partition_warned is False
    assert acc._deferred_target is None
    assert acc._pending_target is None
    assert acc._pending_deadline == 0.0
    assert acc._command_value is None
    assert not acc._command_event.is_set()


def test_worker_backs_off_between_repeated_failures(driver):
    # A deterministic post-connect failure (e.g. a library shape change making
    # _refresh raise every cycle) must not become a tight reconnect/re-auth loop:
    # the worker waits a bounded, growing backoff (5, 10, 20, ...) between
    # successive worker-level failures instead of hammering the cloud login.
    client = FakeClient()
    acc = make_accessory(driver, client)
    waits: list[float] = []

    class _FakeStop:
        def __init__(self):
            self._done = False

        def is_set(self):
            return self._done

        def set(self):
            self._done = True

        def wait(self, delay):
            waits.append(delay)
            if len(waits) >= 3:
                self._done = True
                return True
            return False

    acc._stop = _FakeStop()
    acc._connect_with_retry = lambda: True  # connect always succeeds instantly

    def boom():
        raise RuntimeError("deterministic refresh failure")

    acc._refresh = boom
    acc._worker()
    assert waits == [5.0, 10.0, 20.0]


def test_connect_retry_waits_out_login_throttle(driver):
    # A login block on the *initial connect* path must be waited out for its
    # reported window, not retried on the generic 5s backoff (which would extend
    # the block).
    from visonic import exceptions as vex

    class _FakeStop:
        def __init__(self):
            self.waits = []

        def is_set(self):
            return False

        def wait(self, delay):
            self.waits.append(delay)
            return False

    class ThrottleClient(_ConnectClient):
        def connect(self):
            self.connect_calls += 1
            if self.connect_calls == 1:
                raise vex.LoginTemporaryBlockedError("blocked (44 seconds remaining)")

    client = ThrottleClient()
    acc = make_accessory(driver, client)
    acc._stop = _FakeStop()
    assert acc._connect_with_retry() is True
    assert client.connect_calls == 2
    assert acc._stop.waits == [44]  # honoured the reported window


def test_run_clears_stale_stop_flag(driver):
    # run() must be restartable: a stop flag left set by a previous stop() must
    # be cleared so the new worker actually starts instead of exiting at once.
    import asyncio

    client = _ConnectClient(fatal=True)  # worker exits promptly after connecting
    acc = make_accessory(driver, client)
    acc._stop.set()
    asyncio.run(acc.run())
    assert acc._stop.is_set() is False
    assert acc._thread is not None
    acc._thread.join(timeout=2)
    assert client.connect_calls == 1
