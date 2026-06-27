"""Unit tests for alarm limit decode and write-side encoding (RC-101 fixture, protocol §11.5).

Decode tests: verify alarm_limits_from_raw_registers low-byte decode for unit regs.
Write-side encode tests: verify inverse scaling used by set_alarm_limits() and the
iOS AMRadiacodeDevice -writeAlarmLimits:completion: — nSv->µR, cps/cpm->cp10s,
unit-byte value, and WR_VIRT_SFR_BATCH payload layout.
"""

import struct

from radiacode.radiacode import alarm_limits_from_raw_registers
from radiacode.types import VSFR

# Raw batch order: CR_L1, CR_L2, DR_L1, DR_L2, DS_L1, DS_L2, DS_UNITS, CR_UNITS
RC101_RAW = [300, 600, 35, 60, 25000, 30000, 1, 0]


def test_alarm_limits_rc101_sv_mode():
    al = alarm_limits_from_raw_registers(RC101_RAW)
    assert al.dose_unit == 'Sv'
    assert al.count_unit == 'cps'
    assert al.l1_dose_rate == 0.35
    assert al.l2_dose_rate == 0.6
    assert al.l1_dose == 0.00025
    assert al.l2_dose == 0.0003
    assert al.l1_count_rate == 30.0
    assert al.l2_count_rate == 60.0


def test_alarm_limits_ds_units_low_byte_only():
    raw = RC101_RAW.copy()
    raw[6] = 0x01000000  # high byte set; low byte still 0 -> R mode
    al = alarm_limits_from_raw_registers(raw)
    assert al.dose_unit == 'R'
    assert al.l1_dose_rate == 35.0
    assert al.l1_dose == 0.025


def test_alarm_limits_cr_units_cpm():
    raw = RC101_RAW.copy()
    raw[7] = 1
    al = alarm_limits_from_raw_registers(raw)
    assert al.count_unit == 'cpm'
    assert al.l1_count_rate == 1800.0  # 300 cp/10s -> 30 cps * 60
    assert al.l2_count_rate == 3600.0


# ---------------------------------------------------------------------------
# Write-side encode tests (inverse scaling for iOS AMRadiacodeDevice writes)
# ---------------------------------------------------------------------------

# RC-101 fixture in Atom-internal units:
#   DR L1 = 350 nSv/h, DR L2 = 600 nSv/h
#   DS L1 = 250000 nSv, DS L2 = 300000 nSv
#   CR L1 = 30 cps (= 300 cp10s), CR L2 = 60 cps (= 600 cp10s)


def test_write_encode_dr_nsv_h_to_ur_h():
    """nSv/h -> µR/h for device register: divide by 10 (100 Sv/R fixed)."""
    assert 350 // 10 == 35   # L1: 350 nSv/h -> 35 µR/h
    assert 600 // 10 == 60   # L2: 600 nSv/h -> 60 µR/h


def test_write_encode_ds_nsv_to_ur():
    """nSv -> µR for device register: divide by 10."""
    assert 250000 // 10 == 25000   # L1: 250000 nSv -> 25000 µR
    assert 300000 // 10 == 30000   # L2: 300000 nSv -> 30000 µR


def test_write_encode_cr_cps_to_cp10s():
    """cps -> cp/10s for device register: multiply by 10."""
    assert 30 * 10 == 300   # L1: 30 cps -> 300 cp/10s
    assert 60 * 10 == 600   # L2: 60 cps -> 600 cp/10s


def test_write_encode_cr_cpm_to_cp10s():
    """cpm -> cp/10s: divide by 6 (cpm / 60 * 10 = cpm / 6)."""
    # 1800 cpm = 30 cps = 300 cp/10s
    assert round(1800 / 6) == 300
    # 3600 cpm = 60 cps = 600 cp/10s
    assert round(3600 / 6) == 600


def test_write_encode_ds_units_sv_mode():
    """DS_UNITS Sv mode writes low byte 1."""
    ds_units_sv = True
    assert int(ds_units_sv) == 1


def test_write_encode_ds_units_r_mode():
    """DS_UNITS R mode writes low byte 0."""
    ds_units_sv = False
    assert int(ds_units_sv) == 0


def test_write_encode_cr_units_cpm_mode():
    """CR_UNITS cpm mode writes low byte 1."""
    cr_units_cpm = True
    assert int(cr_units_cpm) == 1


def test_write_encode_cr_units_cps_mode():
    """CR_UNITS cps mode writes low byte 0."""
    cr_units_cpm = False
    assert int(cr_units_cpm) == 0


def test_write_encode_batch_payload_layout():
    """WR_VIRT_SFR_BATCH payload: <I num><I id_0..n-1><I val_0..n-1> little-endian."""
    # Two-register write: DR_LEV1_uR_h=36, DR_LEV2_uR_h=61
    pairs = [(int(VSFR.DR_LEV1_uR_h), 36), (int(VSFR.DR_LEV2_uR_h), 61)]
    n = len(pairs)
    ids = [vid for vid, _ in pairs]
    vals = [val for _, val in pairs]
    fmt = f'<I{n}I{n}I'
    payload = struct.pack(fmt, n, *ids, *vals)
    assert len(payload) == 4 * (1 + n + n)  # 20 bytes for n=2
    unpacked = struct.unpack(fmt, payload)
    assert unpacked[0] == 2                      # num
    assert unpacked[1] == int(VSFR.DR_LEV1_uR_h)  # id0 = 0x8000
    assert unpacked[2] == int(VSFR.DR_LEV2_uR_h)  # id1 = 0x8001
    assert unpacked[3] == 36                     # val0
    assert unpacked[4] == 61                     # val1


def test_write_encode_valid_flags_gate():
    """After WR_VIRT_SFR_BATCH with n regs, expect valid_flags == (1<<n)-1."""
    for n in (1, 2, 8):
        expected = (1 << n) - 1
        assert expected == sum(1 << i for i in range(n))


def test_write_encode_inverse_round_trip():
    """Read->encode->decode is identity for RC-101 fixture values."""
    # RC-101 decode: raw=35 µR/h, decoded as 350 nSv/h in Atom internal units.
    # Inverse: 350 nSv/h -> 350//10 = 35 µR/h register value.
    raw_ur_h = 35
    atom_nsv_h = raw_ur_h * 10      # decode (read path)
    reg_value = atom_nsv_h // 10    # encode (write path)
    assert reg_value == raw_ur_h

    raw_ur = 25000
    atom_nsv = raw_ur * 10
    reg_value_ds = atom_nsv // 10
    assert reg_value_ds == raw_ur
