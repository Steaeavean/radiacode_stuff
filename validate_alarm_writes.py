#!/usr/bin/env python3
"""W1–W13: Read-write-read validation of RadiaCode alarm writes (Phase 0 gate).

Validates all threshold and control register writes before implementing the
editable-threshold UI in atomapp-ios. The device is always restored to its
original state (alarm + ctrl) in the finally block, even on failure.

Checks
------
W1  DR L1/L2 write round-trip  (batch WR_VIRT_SFR_BATCH)
W2  DS L1/L2 write round-trip
W3  CR L1/L2 write round-trip
W4  DS_UNITS Sv<->R toggle round-trip
W5  CR_UNITS cps<->cpm toggle round-trip
W6  SOUND_CTRL bit write via batch (tests whether 0x05xx regs accept batch writes)
W7  VIBRO_CTRL bit write via batch
W8  SOUND_ON / VIBRO_ON toggle via batch
W9  Partial write no-clobber: DR-only write, assert DS/CR/UNITS unchanged (integrated into W1)
W10 Power-cycle persistence (interactive, --test-persistence)
W11 L1 >= L2 ordering: firmware behavior (observational — no fixed pass/fail)
W12 Out-of-range / max-uint32 write: firmware clamping behavior (observational)
W13 BLE-USB write parity: --json + run on both transports, diff results

Usage
-----
  uv run python validate_alarm_writes.py
  uv run python validate_alarm_writes.py --usb
  uv run python validate_alarm_writes.py --skip-ctrl    # skip W6/W7/W8 ctrl tests
  uv run python validate_alarm_writes.py --test-persistence
  uv run python validate_alarm_writes.py --json > /tmp/writes_ble.json
  uv run python validate_alarm_writes.py --usb --json > /tmp/writes_usb.json
  diff /tmp/writes_ble.json /tmp/writes_usb.json       # W13
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from radiacode.transports.bluetooth import DeviceNotFound
from radiacode.types import VSFR

from alarm_probe_lib import (
    ALARM_REG_NAMES,
    DEFAULT_BLE_UUID,
    RC101_FIXTURE,
    AlarmSnapshot,
    batch_read_raw_u32,
    batch_write_raw_u32,
    connect_radiacode,
    decode_low_byte_register,
    decode_sound_ctrl,
    decode_vibro_ctrl,
    read_alarm_snapshot,
    restore_snapshot,
    save_snapshot,
)

# Test values: +1 from RC-101 fixture, staying far below any real alarm level.
_F = RC101_FIXTURE
TEST_DR_L1 = _F['DR_LEV1_uR_h'] + 1   # 36 µR/h
TEST_DR_L2 = _F['DR_LEV2_uR_h'] + 1   # 61 µR/h
TEST_DS_L1 = _F['DS_LEV1_uR'] + 1     # 25001 µR
TEST_DS_L2 = _F['DS_LEV2_uR'] + 1     # 30001 µR
TEST_CR_L1 = _F['CR_LEV1_cp10s'] + 1  # 301 cp/10s
TEST_CR_L2 = _F['CR_LEV2_cp10s'] + 1  # 601 cp/10s


@dataclass
class CheckResult:
    id: str
    label: str
    passed: bool | None  # None = observational (no defined pass/fail)
    lines: list[str] = field(default_factory=list)
    notes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _read_alarm_decoded(rc) -> dict[str, int]:
    """Batch-read 8 alarm regs; return decoded (low-byte for unit selectors)."""
    ids = [int(VSFR[name]) for name in ALARM_REG_NAMES]
    _, raw_words = batch_read_raw_u32(rc, ids)
    return {name: decode_low_byte_register(name, raw)
            for name, raw in zip(ALARM_REG_NAMES, raw_words)}


def _read_ctrl_extended(rc) -> dict[str, int]:
    """Batch-read SOUND_CTRL, VIBRO_CTRL, SOUND_ON, VIBRO_ON decoded."""
    ids = [int(VSFR.SOUND_CTRL), int(VSFR.VIBRO_CTRL), int(VSFR.SOUND_ON), int(VSFR.VIBRO_ON)]
    _, raws = batch_read_raw_u32(rc, ids)
    sc_raw, vc_raw, son_raw, von_raw = raws
    return {
        'SOUND_CTRL': decode_sound_ctrl(sc_raw),
        'VIBRO_CTRL': decode_vibro_ctrl(vc_raw),
        'SOUND_ON': son_raw & 0x1,
        'VIBRO_ON': von_raw & 0x1,
    }


# ---------------------------------------------------------------------------
# W1 + W9: DR L1/L2 round-trip and partial-write no-clobber
# ---------------------------------------------------------------------------

def check_w1_and_w9(rc, baseline: AlarmSnapshot) -> tuple[CheckResult, CheckResult]:
    """W1 DR L1/L2 write round-trip; W9 non-DR regs unchanged after DR-only write."""
    lines_w1: list[str] = []
    lines_w9: list[str] = []
    notes: dict[str, Any] = {}

    pairs = [(int(VSFR.DR_LEV1_uR_h), TEST_DR_L1), (int(VSFR.DR_LEV2_uR_h), TEST_DR_L2)]
    vf = batch_write_raw_u32(rc, pairs)
    expected_vf = (1 << len(pairs)) - 1
    write_ok = vf == expected_vf
    lines_w1.append(f'  write valid_flags=0x{vf:02X} expected=0x{expected_vf:02X} {"PASS" if write_ok else "FAIL"}')
    notes['valid_flags_hex'] = f'0x{vf:02X}'

    after = _read_alarm_decoded(rc)
    dr1_ok = after['DR_LEV1_uR_h'] == TEST_DR_L1
    dr2_ok = after['DR_LEV2_uR_h'] == TEST_DR_L2
    lines_w1.append(f'  DR L1: expected={TEST_DR_L1} actual={after["DR_LEV1_uR_h"]} {"PASS" if dr1_ok else "FAIL"}')
    lines_w1.append(f'  DR L2: expected={TEST_DR_L2} actual={after["DR_LEV2_uR_h"]} {"PASS" if dr2_ok else "FAIL"}')

    # W9: all non-DR regs must match baseline
    skip = {'DR_LEV1_uR_h', 'DR_LEV2_uR_h'}
    w9_pass = True
    for name in ALARM_REG_NAMES:
        if name in skip:
            continue
        exp = baseline.alarm_decoded[name]
        act = after[name]
        ok = act == exp
        w9_pass = w9_pass and ok
        lines_w9.append(f'  {name}: expected={exp} actual={act} {"PASS" if ok else "FAIL (CLOBBERED!)"}')

    # Inline restore for DR
    restore = [(int(VSFR.DR_LEV1_uR_h), baseline.alarm_raw['DR_LEV1_uR_h']),
               (int(VSFR.DR_LEV2_uR_h), baseline.alarm_raw['DR_LEV2_uR_h'])]
    batch_write_raw_u32(rc, restore)

    w1 = CheckResult('W1', 'DR L1/L2 write round-trip', write_ok and dr1_ok and dr2_ok, lines_w1, notes)
    w9 = CheckResult('W9', 'Partial write: non-DR regs unchanged (no clobber)', w9_pass, lines_w9)
    return w1, w9


# ---------------------------------------------------------------------------
# W2: DS L1/L2
# ---------------------------------------------------------------------------

def check_w2(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    pairs = [(int(VSFR.DS_LEV1_uR), TEST_DS_L1), (int(VSFR.DS_LEV2_uR), TEST_DS_L2)]
    vf = batch_write_raw_u32(rc, pairs)
    expected_vf = (1 << len(pairs)) - 1
    write_ok = vf == expected_vf
    lines.append(f'  write valid_flags=0x{vf:02X} expected=0x{expected_vf:02X} {"PASS" if write_ok else "FAIL"}')

    after = _read_alarm_decoded(rc)
    ds1_ok = after['DS_LEV1_uR'] == TEST_DS_L1
    ds2_ok = after['DS_LEV2_uR'] == TEST_DS_L2
    lines.append(f'  DS L1: expected={TEST_DS_L1} actual={after["DS_LEV1_uR"]} {"PASS" if ds1_ok else "FAIL"}')
    lines.append(f'  DS L2: expected={TEST_DS_L2} actual={after["DS_LEV2_uR"]} {"PASS" if ds2_ok else "FAIL"}')

    batch_write_raw_u32(rc, [(int(VSFR.DS_LEV1_uR), baseline.alarm_raw['DS_LEV1_uR']),
                              (int(VSFR.DS_LEV2_uR), baseline.alarm_raw['DS_LEV2_uR'])])
    return CheckResult('W2', 'DS (accumulated dose) L1/L2 write round-trip',
                       write_ok and ds1_ok and ds2_ok, lines)


# ---------------------------------------------------------------------------
# W3: CR L1/L2
# ---------------------------------------------------------------------------

def check_w3(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    pairs = [(int(VSFR.CR_LEV1_cp10s), TEST_CR_L1), (int(VSFR.CR_LEV2_cp10s), TEST_CR_L2)]
    vf = batch_write_raw_u32(rc, pairs)
    expected_vf = (1 << len(pairs)) - 1
    write_ok = vf == expected_vf
    lines.append(f'  write valid_flags=0x{vf:02X} expected=0x{expected_vf:02X} {"PASS" if write_ok else "FAIL"}')

    after = _read_alarm_decoded(rc)
    cr1_ok = after['CR_LEV1_cp10s'] == TEST_CR_L1
    cr2_ok = after['CR_LEV2_cp10s'] == TEST_CR_L2
    lines.append(f'  CR L1: expected={TEST_CR_L1} actual={after["CR_LEV1_cp10s"]} {"PASS" if cr1_ok else "FAIL"}')
    lines.append(f'  CR L2: expected={TEST_CR_L2} actual={after["CR_LEV2_cp10s"]} {"PASS" if cr2_ok else "FAIL"}')

    batch_write_raw_u32(rc, [(int(VSFR.CR_LEV1_cp10s), baseline.alarm_raw['CR_LEV1_cp10s']),
                              (int(VSFR.CR_LEV2_cp10s), baseline.alarm_raw['CR_LEV2_cp10s'])])
    return CheckResult('W3', 'CR (count-rate) L1/L2 write round-trip',
                       write_ok and cr1_ok and cr2_ok, lines)


# ---------------------------------------------------------------------------
# W4: DS_UNITS toggle
# ---------------------------------------------------------------------------

def check_w4(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    original = baseline.alarm_decoded['DS_UNITS']
    toggled = 1 - original
    lines.append(f'  DS_UNITS: {original} ({"Sv" if original else "R"}) -> '
                 f'{toggled} ({"Sv" if toggled else "R"})')

    vf = batch_write_raw_u32(rc, [(int(VSFR.DS_UNITS), toggled)])
    write_ok = vf == 0x1
    lines.append(f'  write valid_flags=0x{vf:02X} {"PASS" if write_ok else "FAIL"}')

    after = _read_alarm_decoded(rc)
    rb = after['DS_UNITS']
    rb_ok = rb == toggled
    lines.append(f'  read-back DS_UNITS={rb} expected={toggled} {"PASS" if rb_ok else "FAIL"}')

    batch_write_raw_u32(rc, [(int(VSFR.DS_UNITS), original)])
    restore_rb = _read_alarm_decoded(rc)
    restore_ok = restore_rb['DS_UNITS'] == original
    lines.append(f'  restore DS_UNITS={restore_rb["DS_UNITS"]} expected={original} {"PASS" if restore_ok else "FAIL"}')

    return CheckResult('W4', 'DS_UNITS Sv<->R toggle round-trip',
                       write_ok and rb_ok and restore_ok, lines)


# ---------------------------------------------------------------------------
# W5: CR_UNITS toggle
# ---------------------------------------------------------------------------

def check_w5(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    original = baseline.alarm_decoded['CR_UNITS']
    toggled = 1 - original
    lines.append(f'  CR_UNITS: {original} ({"cpm" if original else "cps"}) -> '
                 f'{toggled} ({"cpm" if toggled else "cps"})')

    vf = batch_write_raw_u32(rc, [(int(VSFR.CR_UNITS), toggled)])
    write_ok = vf == 0x1
    lines.append(f'  write valid_flags=0x{vf:02X} {"PASS" if write_ok else "FAIL"}')

    after = _read_alarm_decoded(rc)
    rb = after['CR_UNITS']
    rb_ok = rb == toggled
    lines.append(f'  read-back CR_UNITS={rb} expected={toggled} {"PASS" if rb_ok else "FAIL"}')

    batch_write_raw_u32(rc, [(int(VSFR.CR_UNITS), original)])
    restore_rb = _read_alarm_decoded(rc)
    restore_ok = restore_rb['CR_UNITS'] == original
    lines.append(f'  restore CR_UNITS={restore_rb["CR_UNITS"]} expected={original} {"PASS" if restore_ok else "FAIL"}')

    return CheckResult('W5', 'CR_UNITS cps<->cpm toggle round-trip',
                       write_ok and rb_ok and restore_ok, lines)


# ---------------------------------------------------------------------------
# W6: SOUND_CTRL via WR_VIRT_SFR_BATCH
# (Tests whether 0x05xx registers accept batch writes — key for iOS implementation)
# ---------------------------------------------------------------------------

def check_w6(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    original = baseline.ctrl_decoded.get('SOUND_CTRL', 0)
    # Toggle bit 5 (DOSE_ALARM_1); safe temporary change.
    test_val = original ^ (1 << 5)
    lines.append(f'  SOUND_CTRL: 0x{original:04X} -> 0x{test_val:04X} (toggle bit 5 DOSE_ALARM_1)')

    vf = batch_write_raw_u32(rc, [(int(VSFR.SOUND_CTRL), test_val)])
    write_ok = vf == 0x1
    lines.append(f'  write valid_flags=0x{vf:02X} {"PASS" if write_ok else "FAIL (batch write rejected for 0x05xx reg?)"}')

    after = _read_ctrl_extended(rc)
    rb = after['SOUND_CTRL']
    rb_ok = rb == test_val
    lines.append(f'  read-back=0x{rb:04X} expected=0x{test_val:04X} {"PASS" if rb_ok else "FAIL"}')

    orig_raw = baseline.ctrl_raw.get('SOUND_CTRL', original)
    batch_write_raw_u32(rc, [(int(VSFR.SOUND_CTRL), orig_raw)])
    after_r = _read_ctrl_extended(rc)
    restore_ok = after_r['SOUND_CTRL'] == original
    lines.append(f'  restore=0x{after_r["SOUND_CTRL"]:04X} expected=0x{original:04X} {"PASS" if restore_ok else "FAIL"}')

    return CheckResult('W6', 'SOUND_CTRL bit write round-trip (WR_VIRT_SFR_BATCH on 0x05xx)',
                       write_ok and rb_ok and restore_ok, lines)


# ---------------------------------------------------------------------------
# W7: VIBRO_CTRL via WR_VIRT_SFR_BATCH
# ---------------------------------------------------------------------------

def check_w7(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    original = baseline.ctrl_decoded.get('VIBRO_CTRL', 0)
    test_val = original ^ (1 << 5)
    lines.append(f'  VIBRO_CTRL: 0x{original:02X} -> 0x{test_val:02X} (toggle bit 5)')

    vf = batch_write_raw_u32(rc, [(int(VSFR.VIBRO_CTRL), test_val)])
    write_ok = vf == 0x1
    lines.append(f'  write valid_flags=0x{vf:02X} {"PASS" if write_ok else "FAIL"}')

    after = _read_ctrl_extended(rc)
    rb = after['VIBRO_CTRL']
    rb_ok = rb == test_val
    lines.append(f'  read-back=0x{rb:02X} expected=0x{test_val:02X} {"PASS" if rb_ok else "FAIL"}')

    orig_raw = baseline.ctrl_raw.get('VIBRO_CTRL', original)
    batch_write_raw_u32(rc, [(int(VSFR.VIBRO_CTRL), orig_raw)])
    after_r = _read_ctrl_extended(rc)
    restore_ok = after_r['VIBRO_CTRL'] == original
    lines.append(f'  restore=0x{after_r["VIBRO_CTRL"]:02X} expected=0x{original:02X} {"PASS" if restore_ok else "FAIL"}')

    return CheckResult('W7', 'VIBRO_CTRL bit write round-trip (WR_VIRT_SFR_BATCH on 0x05xx)',
                       write_ok and rb_ok and restore_ok, lines)


# ---------------------------------------------------------------------------
# W8: SOUND_ON / VIBRO_ON toggle via WR_VIRT_SFR_BATCH
# ---------------------------------------------------------------------------

def check_w8(rc) -> CheckResult:
    lines: list[str] = []
    before = _read_ctrl_extended(rc)
    orig_son = before['SOUND_ON']
    orig_von = before['VIBRO_ON']
    test_son = 1 - orig_son
    test_von = 1 - orig_von
    lines.append(f'  SOUND_ON: {orig_son}->{test_son}  VIBRO_ON: {orig_von}->{test_von}')

    vf = batch_write_raw_u32(rc, [(int(VSFR.SOUND_ON), test_son), (int(VSFR.VIBRO_ON), test_von)])
    write_ok = vf == 0x3
    lines.append(f'  write valid_flags=0x{vf:02X} expected=0x03 {"PASS" if write_ok else "FAIL"}')

    after = _read_ctrl_extended(rc)
    son_ok = after['SOUND_ON'] == test_son
    von_ok = after['VIBRO_ON'] == test_von
    lines.append(f'  SOUND_ON read-back={after["SOUND_ON"]} expected={test_son} {"PASS" if son_ok else "FAIL"}')
    lines.append(f'  VIBRO_ON read-back={after["VIBRO_ON"]} expected={test_von} {"PASS" if von_ok else "FAIL"}')

    batch_write_raw_u32(rc, [(int(VSFR.SOUND_ON), orig_son), (int(VSFR.VIBRO_ON), orig_von)])
    after_r = _read_ctrl_extended(rc)
    restore_ok = after_r['SOUND_ON'] == orig_son and after_r['VIBRO_ON'] == orig_von
    lines.append(f'  restore SOUND_ON={after_r["SOUND_ON"]} VIBRO_ON={after_r["VIBRO_ON"]} '
                 f'{"PASS" if restore_ok else "FAIL"}')

    return CheckResult('W8', 'SOUND_ON / VIBRO_ON toggle round-trip (WR_VIRT_SFR_BATCH)',
                       write_ok and son_ok and von_ok and restore_ok, lines)


# ---------------------------------------------------------------------------
# W10: Power-cycle persistence (interactive)
# ---------------------------------------------------------------------------

def check_w10_persistence(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    test_dr = TEST_DR_L1 + 5  # 41 µR/h — distinct from W1 test value
    lines.append(f'  Writing DR_LEV1={test_dr} µR/h for persistence test…')

    vf = batch_write_raw_u32(rc, [(int(VSFR.DR_LEV1_uR_h), test_dr)])
    after_write = _read_alarm_decoded(rc)
    written = after_write['DR_LEV1_uR_h'] == test_dr
    lines.append(f'  pre-cycle read-back={after_write["DR_LEV1_uR_h"]} expected={test_dr} '
                 f'{"OK" if written else "WRITE FAILED"}')
    if not written:
        batch_write_raw_u32(rc, [(int(VSFR.DR_LEV1_uR_h), baseline.alarm_raw['DR_LEV1_uR_h'])])
        return CheckResult('W10', 'Power-cycle persistence', False, lines)

    print()
    print('=== W10: POWER-CYCLE TEST (interactive) ===')
    print(f'  DR_LEV1 is now {test_dr} µR/h on the device.')
    print('  1. Power OFF the RadiaCode. Wait 5 seconds.')
    print('  2. Power it back ON.')
    print('  3. Wait for the device to reconnect (BLE) or reconnect via USB.')
    input('  4. Press Enter when ready to read back…')

    try:
        after_cycle = _read_alarm_decoded(rc)
        persisted = after_cycle['DR_LEV1_uR_h'] == test_dr
        lines.append(f'  post-cycle DR_LEV1={after_cycle["DR_LEV1_uR_h"]} expected={test_dr}')
        if persisted:
            lines.append('  RESULT: writes SURVIVE power cycle (persistent storage)')
        else:
            lines.append(f'  RESULT: writes DO NOT survive power cycle '
                         f'(device reset to {after_cycle["DR_LEV1_uR_h"]} after power-off)')
        passed: bool | None = persisted
    except Exception as exc:
        lines.append(f'  ERROR reading after power-cycle: {exc}')
        passed = False

    batch_write_raw_u32(rc, [(int(VSFR.DR_LEV1_uR_h), baseline.alarm_raw['DR_LEV1_uR_h'])])
    return CheckResult('W10', 'Power-cycle persistence (interactive)', passed, lines)


# ---------------------------------------------------------------------------
# W11: L1 >= L2 ordering (observational)
# ---------------------------------------------------------------------------

def check_w11_ordering(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    # Write L1 > L2 (inverted order): L1=65, L2=30 for RC-101 fixture.
    inv_l1 = _F['DR_LEV2_uR_h'] + 5   # 65 µR/h
    inv_l2 = _F['DR_LEV1_uR_h'] - 5   # 30 µR/h
    lines.append(f'  Writing DR_L1={inv_l1} µR/h > DR_L2={inv_l2} µR/h (inverted; normally L1<L2)')

    vf = batch_write_raw_u32(rc, [(int(VSFR.DR_LEV1_uR_h), inv_l1),
                                   (int(VSFR.DR_LEV2_uR_h), inv_l2)])
    lines.append(f'  write valid_flags=0x{vf:02X}')

    after = _read_alarm_decoded(rc)
    rb_l1, rb_l2 = after['DR_LEV1_uR_h'], after['DR_LEV2_uR_h']
    lines.append(f'  read-back DR_L1={rb_l1} DR_L2={rb_l2}')

    if rb_l1 == inv_l1 and rb_l2 == inv_l2:
        observation = 'firmware ACCEPTS L1>L2 without enforcement (iOS must validate)'
    elif rb_l1 == inv_l2 and rb_l2 == inv_l1:
        observation = 'firmware SWAPPED to enforce L1<L2'
    elif rb_l1 == rb_l2:
        observation = 'firmware CLAMPED to L1==L2'
    else:
        observation = f'firmware result unclear: L1={rb_l1}, L2={rb_l2}'
    lines.append(f'  OBSERVATION: {observation}')

    batch_write_raw_u32(rc, [(int(VSFR.DR_LEV1_uR_h), baseline.alarm_raw['DR_LEV1_uR_h']),
                              (int(VSFR.DR_LEV2_uR_h), baseline.alarm_raw['DR_LEV2_uR_h'])])
    return CheckResult('W11', 'L1>=L2 ordering: firmware behavior', None, lines,
                       {'inv_l1': inv_l1, 'inv_l2': inv_l2, 'rb_l1': rb_l1, 'rb_l2': rb_l2,
                        'observation': observation})


# ---------------------------------------------------------------------------
# W12: Max uint32 write (observational)
# ---------------------------------------------------------------------------

def check_w12_max_value(rc, baseline: AlarmSnapshot) -> CheckResult:
    lines: list[str] = []
    MAX_U32 = 0xFFFFFFFF
    lines.append(f'  Writing DR_LEV1=0x{MAX_U32:08X} (max uint32 = {MAX_U32} µR/h)')

    vf = batch_write_raw_u32(rc, [(int(VSFR.DR_LEV1_uR_h), MAX_U32)])
    lines.append(f'  write valid_flags=0x{vf:02X}')

    after = _read_alarm_decoded(rc)
    rb = after['DR_LEV1_uR_h']
    lines.append(f'  read-back DR_LEV1={rb} (0x{rb:08X})')

    if rb == MAX_U32:
        observation = 'firmware stores max uint32 verbatim (iOS must enforce upper bound)'
    elif rb == 0:
        observation = 'firmware REJECTED write (0 returned — check valid_flags)'
    else:
        observation = f'firmware CLAMPED to {rb} (0x{rb:08X})'
    lines.append(f'  OBSERVATION: {observation}')

    batch_write_raw_u32(rc, [(int(VSFR.DR_LEV1_uR_h), baseline.alarm_raw['DR_LEV1_uR_h'])])
    verify = _read_alarm_decoded(rc)
    restore_ok = verify['DR_LEV1_uR_h'] == baseline.alarm_decoded['DR_LEV1_uR_h']
    lines.append(f'  restore DR_LEV1={verify["DR_LEV1_uR_h"]} expected={baseline.alarm_decoded["DR_LEV1_uR_h"]} '
                 f'{"OK" if restore_ok else "RESTORE FAILED"}')

    return CheckResult('W12', 'Max uint32 write: firmware clamping behavior', None, lines,
                       {'max_written': MAX_U32, 'readback': rb, 'observation': observation})


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description='W1-W13 write validation for RadiaCode alarm registers.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split('Usage')[0],
    )
    transport = p.add_mutually_exclusive_group()
    transport.add_argument('--usb', action='store_true', help='Connect over USB')
    p.add_argument('--bluetooth-address', default=None,
                   help=f'BLE UUID (default RC-101 {DEFAULT_BLE_UUID})')
    p.add_argument('--bluetooth-name', default=None, help='BLE device name prefix scan')
    p.add_argument('--serial-number', default=None, help='USB serial number filter')
    p.add_argument('--snapshot', default=None, metavar='PATH',
                   help='Save baseline snapshot JSON to PATH')
    p.add_argument('--skip-ctrl', action='store_true',
                   help='Skip W6/W7/W8 ctrl-register write tests')
    p.add_argument('--test-persistence', action='store_true',
                   help='Run W10 interactive power-cycle persistence test')
    p.add_argument('--json', dest='output_json', action='store_true',
                   help='Output JSON report (for W13 BLE/USB diff comparison)')
    return p


def main() -> int:
    args = build_parser().parse_args()

    print('Connecting…', file=sys.stderr)
    try:
        rc, transport = connect_radiacode(
            usb=args.usb,
            bluetooth_address=args.bluetooth_address,
            bluetooth_name=args.bluetooth_name,
            serial_number=args.serial_number,
        )
    except DeviceNotFound as exc:
        print(f'ERROR: device not found: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:
        print(f'ERROR: connect failed: {exc}', file=sys.stderr)
        return 1

    print(f'Capturing baseline ({transport})…', file=sys.stderr)
    baseline = read_alarm_snapshot(rc, transport=transport, include_ctrl=True)
    if args.snapshot:
        save_snapshot(Path(args.snapshot), baseline)
    print(f'  serial={baseline.serial} alarm_valid_flags=0x{baseline.alarm_valid_flags:08X}',
          file=sys.stderr)
    if not baseline.ctrl_raw and not args.skip_ctrl:
        print('  WARNING: ctrl registers not in baseline; W6/W7/W8 may be unreliable', file=sys.stderr)

    results: list[CheckResult] = []
    all_required_pass = True

    try:
        w1, w9 = check_w1_and_w9(rc, baseline)
        results.extend([w1, w9])
        results.append(check_w2(rc, baseline))
        results.append(check_w3(rc, baseline))
        results.append(check_w4(rc, baseline))
        results.append(check_w5(rc, baseline))

        if not args.skip_ctrl:
            results.append(check_w6(rc, baseline))
            results.append(check_w7(rc, baseline))
            results.append(check_w8(rc))

        if args.test_persistence:
            results.append(check_w10_persistence(rc, baseline))

        results.append(check_w11_ordering(rc, baseline))
        results.append(check_w12_max_value(rc, baseline))

    finally:
        print('Restoring baseline (alarm + ctrl)…', file=sys.stderr)
        ok = restore_snapshot(rc, baseline, restore_ctrl=True)
        print(f'  restore {"OK" if ok else "WARN: partial failure"}', file=sys.stderr)
        try:
            rc.close()
        except Exception:
            pass

    for r in results:
        if r.passed is not None and not r.passed:
            all_required_pass = False

    if args.output_json:
        report: dict[str, Any] = {
            'transport': transport,
            'serial': baseline.serial,
            'baseline_alarm_decoded': baseline.alarm_decoded,
            'baseline_ctrl_decoded': baseline.ctrl_decoded,
            'checks': [r.to_dict() for r in results],
            'all_required_pass': all_required_pass,
        }
        print(json.dumps(report, indent=2))
        return 0 if all_required_pass else 1

    # Human-readable
    print()
    for r in results:
        tag = 'OBS' if r.passed is None else ('PASS' if r.passed else 'FAIL')
        print(f'== {r.id}: {r.label} [{tag}] ==')
        print('\n'.join(r.lines))
        print()

    print('== W13: BLE-USB write parity (manual) ==')
    print('  uv run python validate_alarm_writes.py --json > /tmp/writes_ble.json')
    print('  uv run python validate_alarm_writes.py --usb --json > /tmp/writes_usb.json')
    print('  diff /tmp/writes_ble.json /tmp/writes_usb.json')
    print()

    required_ids = [r.id for r in results if r.passed is not None]
    failed_ids = [r.id for r in results if r.passed is not None and not r.passed]
    obs_ids = [r.id for r in results if r.passed is None]
    print(f'Required checks: {", ".join(required_ids)}')
    print(f'Observational:   {", ".join(obs_ids)} (no fixed pass/fail — see notes above)')
    if all_required_pass:
        print(f'\nRESULT: all required write checks PASSED. Phase 0 write gate CLOSED.')
        return 0
    print(f'\nRESULT: FAILED checks: {", ".join(failed_ids)}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
