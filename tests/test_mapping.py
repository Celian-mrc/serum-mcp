from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from serum_mcp import config
from serum_mcp.generation.spec import (
    ArpPatternNoteSpec,
    ArpSpec,
    EnvelopeSpec,
    FilterSpec,
    FxUnitSpec,
    GlobalSpec,
    LfoCurvePointSpec,
    LfoSpec,
    ModRouteSpec,
    OscillatorSpec,
    PresetSpec,
    VoiceUnisonSpec,
)
from serum_mcp.preset.introspect import count_unmodeled_fx_units, extract_spec
from serum_mcp.preset.mapping import apply_spec
from serum_mcp.preset.packer import SerumPreset, pack_bytes, unpack_bytes, unpack_file
from serum_mcp.preset.safety import scan_wire_types
from serum_mcp.preset.validator import ParamValidationError

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture
def init_data():
    return unpack_file(FIXTURES_DIR / "init_preset.SerumPreset").data


@pytest.fixture
def tables_dir(tmp_path, monkeypatch):
    """Redirect config.get_tables_dir() to a throwaway directory so tests
    that synthesize custom wavetables don't write into the user's real
    Serum Tables folder."""
    monkeypatch.setenv(config.TABLES_ENV_VAR, str(tmp_path))
    return tmp_path


@pytest.fixture
def samples_dir(tmp_path, monkeypatch):
    """Redirect config.get_samples_dir() to a throwaway directory so tests
    that copy one-shots for SampleOsc playback don't write into the user's
    real Serum Samples folder."""
    dest = tmp_path / "Samples"
    dest.mkdir()
    monkeypatch.setenv(config.SAMPLES_ENV_VAR, str(dest))
    return dest


def _write_wav_fixture(path: Path, *, num_samples: int = 4410, sample_rate: int = 44100) -> None:
    """Minimal real WAV file for sample_playback_source tests -- 16-bit PCM
    mono, small enough to keep tests fast."""
    import struct as _struct

    import numpy as _np

    t = _np.linspace(0, 1, num_samples, endpoint=False)
    tone = (0.5 * _np.sin(2 * _np.pi * 440 * t) * 32767).astype("<i2")
    data = tone.tobytes()
    fmt_chunk = _struct.pack("<HHIIHH", 1, 1, sample_rate, sample_rate * 2, 2, 16)
    body = bytearray()
    body += b"fmt " + _struct.pack("<I", len(fmt_chunk)) + fmt_chunk
    body += b"data" + _struct.pack("<I", len(data)) + data
    riff = bytearray(b"RIFF")
    riff += _struct.pack("<I", 4 + len(body))
    riff += b"WAVE"
    riff += body
    path.write_bytes(bytes(riff))


def _write_stereo_wav_fixture(
    path: Path,
    *,
    left_amp: float = 0.8,
    right_amp: float = 0.4,
    num_samples: int = 4410,
    sample_rate: int = 44100,
) -> None:
    """A stereo WAV fixture with a deliberate left/right level imbalance,
    for sample_center_pan tests."""
    import struct as _struct

    import numpy as _np

    t = _np.linspace(0, 1, num_samples, endpoint=False)
    left = (left_amp * _np.sin(2 * _np.pi * 440 * t) * 32767).astype("<i2")
    right = (right_amp * _np.sin(2 * _np.pi * 440 * t) * 32767).astype("<i2")
    interleaved = _np.empty(num_samples * 2, dtype="<i2")
    interleaved[0::2] = left
    interleaved[1::2] = right
    data = interleaved.tobytes()
    fmt_chunk = _struct.pack("<HHIIHH", 1, 2, sample_rate, sample_rate * 4, 4, 16)
    body = bytearray()
    body += b"fmt " + _struct.pack("<I", len(fmt_chunk)) + fmt_chunk
    body += b"data" + _struct.pack("<I", len(data)) + data
    riff = bytearray(b"RIFF")
    riff += _struct.pack("<I", 4 + len(body))
    riff += b"WAVE"
    riff += body
    path.write_bytes(bytes(riff))


def test_simple_bass_end_to_end(init_data):
    spec = PresetSpec(
        name="BA - Test Bass",
        description="Simple low-pass filtered bass for testing.",
        oscillators=[OscillatorSpec(enabled=True, octave=-1, volume=0.8)],
        filters=[FilterSpec(enabled=True, type="lowpass_24", cutoff=0.35, resonance=15)],
        envelopes=[EnvelopeSpec(attack=0.001, decay=0.3, sustain=0.6, release=0.2)],
    )

    data = apply_spec(init_data, spec)

    # kParamEnable is stored as a CBOR float (1.0/0.0) in real Serum
    # presets, not a native CBOR bool -- writing a real bool crashes
    # Serum's loader (confirmed against a live FL Studio install).
    assert data["Oscillator0"]["plainParams"]["kParamEnable"] == 1.0
    assert type(data["Oscillator0"]["plainParams"]["kParamEnable"]) is float
    assert data["Oscillator0"]["plainParams"]["kParamOctave"] == -1.0
    assert data["VoiceFilter0"]["plainParams"]["kParamType"] == "L24"
    assert data["VoiceFilter0"]["plainParams"]["kParamFreq"] == 0.35
    assert data["Env0"]["plainParams"]["kParamSustain"] == 0.6

    # The result must still be a valid, round-trippable Serum container.
    packed = SerumPreset(metadata={"presetName": spec.name}, data=data)
    again = unpack_bytes(pack_bytes(packed))
    assert again.data == data


def test_untouched_oscillators_are_left_alone(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True)],  # only Osc A
    )
    data = apply_spec(init_data, spec)
    # Osc B (Oscillator1) must be byte-for-byte identical to the base fixture.
    assert data["Oscillator1"] == init_data["Oscillator1"]


def test_fx_chain_round_trips_through_introspection(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXReverb", wet=40.0, params={"kParamSize": 60.0})],
    )
    data = apply_spec(init_data, spec)
    fx_entry = data["FXRack0"]["FX"][0]
    assert fx_entry["type"] == 6  # FXReverb id
    assert fx_entry["FXReverb"]["plainParams"]["kParamWet"] == 40.0

    extracted = extract_spec(data)
    assert extracted.fx_chain[0].type == "FXReverb"
    assert extracted.fx_chain[0].wet == 40.0
    assert extracted.fx_chain[0].params["kParamSize"] == 60.0


def test_reverb_full_param_set_is_written_and_round_trips(init_data):
    """The reverb keys decoded 2026-12-14 (decay, real pre-delay, low cut, damping,
    Vintage scale pair, plate type) must pass validation, reach plainParams, and
    survive extract_spec -- the bool pre-delay sync as a CBOR-safe float."""
    params = {
        "kParamType": "kPlate",
        "kParamSize": 55.0,
        "kParamDelay": 30.0,
        "kParamPreDelay": 0.02,
        "kParamPreDelayBeatSync": True,
        "kParamFreq": 30.0,
        "kParamFreqB": 40.0,
        "kParamFeedback": 19.0,
        "kParamFreqC": 48.0,
        "kParamMode": 49.0,
        "kParamVintageScale": 50.0,
        "kParamVintageScaleB": 55.0,
        "kParamLevelOut": 0.5,
        "kParamWidth": 90.0,
    }
    spec = PresetSpec(
        name="X", description="", fx_chain=[FxUnitSpec(type="FXReverb", wet=35.0, params=params)]
    )
    data = apply_spec(init_data, spec)
    written = data["FXRack0"]["FX"][0]["FXReverb"]["plainParams"]
    assert written["kParamPreDelayBeatSync"] == 1.0
    assert type(written["kParamPreDelayBeatSync"]) is float
    for key, value in params.items():
        if key != "kParamPreDelayBeatSync":
            assert written[key] == value
    extracted = extract_spec(data).fx_chain[0]
    assert extracted.wet == 35.0
    assert extracted.params["kParamDelay"] == 30.0
    assert extracted.params["kParamType"] == "kPlate"


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [("kParamPreDelay", 3.0), ("kParamFreq", 120.0), ("kParamType", "kRoom")],
)
def test_reverb_out_of_range_values_rejected(init_data, key, bad_value):
    spec = PresetSpec(
        name="X", description="", fx_chain=[FxUnitSpec(type="FXReverb", params={key: bad_value})]
    )
    with pytest.raises(ParamValidationError):
        apply_spec(init_data, spec)


@pytest.mark.parametrize(
    ("fx_type", "extra_params"),
    [
        ("FXBode", {"kParamShift": 20.0, "kParamRange": 500.0}),
        ("FXHyperD", {"kParamUnison": 4.0, "kParamDetune": 30.0}),
        ("FXConv", {"kParamSize": 200.0}),
        ("FXUtils", {"kParamWidth": 150.0}),
    ],
)
def test_previously_uncovered_fx_types(init_data, fx_type, extra_params):
    spec = PresetSpec(
        name="X", description="", fx_chain=[FxUnitSpec(type=fx_type, params=extra_params)]
    )
    data = apply_spec(init_data, spec)
    entry = data["FXRack0"]["FX"][0]
    for key, value in extra_params.items():
        assert entry[fx_type]["plainParams"][key] == value


def test_invalid_fx_param_rejected(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXReverb", params={"kParamWet": 500.0})],
    )
    with pytest.raises(ParamValidationError):
        apply_spec(init_data, spec)


def test_extract_spec_matches_known_defaults(init_data):
    spec = extract_spec(init_data)
    assert spec.oscillators[0].enabled is True
    assert spec.oscillators[1].enabled is False
    assert spec.filters[0].enabled is False
    assert spec.envelopes[0].sustain == 1.0
    assert spec.mod_routes == []


def test_mod_route_reuses_default_sentinel_slots(init_data):
    # Real third-party presets (found live 2026-09-30 on BRAINWAVEZ's Ternion
    # Evolving Bass Main) store all 64 ModSlots, with unused ones as just
    # {"plainParams": "default"} and no source/destination. Those are free,
    # not occupied.
    base = copy.deepcopy(init_data)
    base["ModSlot0"] = {
        "destModuleID": 0,
        "destModuleParamID": 3,
        "destModuleParamName": "kParamFreq",
        "destModuleTypeString": "VoiceFilter",
        "plainParams": {"kParamAmount": 24.0},
        "source": [6, 0],
    }
    for i in range(1, 64):
        base[f"ModSlot{i}"] = {"plainParams": "default"}
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[ModRouteSpec(source="macro2", destination="oscillator0.pan", amount=-25.0)],
    )
    data = apply_spec(base, spec)

    assert data["ModSlot0"]["source"] == [6, 0]  # existing route untouched
    assert data["ModSlot1"]["source"] == [27, 0]  # first sentinel slot reused


def test_mod_route_round_trips_through_introspection(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="lfo0", destination="filter0.cutoff", amount=53.2, bipolar=True),
            ModRouteSpec(source="macro2", destination="oscillator0.pan", amount=-25.0),
            ModRouteSpec(source="velocity", destination="env0.decay", amount=30.0),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["source"] == [6, 0]  # lfo0
    assert data["ModSlot0"]["destModuleTypeString"] == "VoiceFilter"
    assert data["ModSlot0"]["destModuleParamName"] == "kParamFreq"
    assert data["ModSlot0"]["destModuleParamID"] == 3
    assert data["ModSlot0"]["plainParams"]["kParamAmount"] == 53.2
    assert data["ModSlot0"]["plainParams"]["kParamBipolar"] == 1.0
    assert type(data["ModSlot0"]["plainParams"]["kParamBipolar"]) is float

    assert data["ModSlot1"]["source"] == [27, 0]  # macro2
    assert data["ModSlot2"]["source"] == [16, 0]  # velocity

    extracted = extract_spec(data)
    routes = {r.destination: r for r in extracted.mod_routes}
    assert routes["filter0.cutoff"].source == "lfo0"
    assert routes["filter0.cutoff"].amount == 53.2
    assert routes["oscillator0.pan"].source == "macro2"
    assert routes["oscillator0.pan"].amount == -25.0
    assert routes["env0.decay"].source == "velocity"
    assert routes["env0.decay"].amount == 30.0


def test_mod_route_2026_07_29_probe_sources_round_trip(init_data):
    """mod_wheel/pitch_bend/key_track/env0/random1/random2/random_discrete --
    all confirmed live 2026-07-29 via direct probing of a real Serum 2
    instance (see docs/PARAMETER_SCHEMA.md §6)."""
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="mod_wheel", destination="filter0.cutoff", amount=10.0),
            ModRouteSpec(source="pitch_bend", destination="filter0.cutoff", amount=11.0),
            ModRouteSpec(source="key_track", destination="filter0.cutoff", amount=12.0),
            ModRouteSpec(source="env0", destination="filter0.cutoff", amount=13.0),
            ModRouteSpec(source="random1", destination="filter0.cutoff", amount=14.0),
            ModRouteSpec(source="random2", destination="filter0.cutoff", amount=15.0),
            ModRouteSpec(source="random_discrete", destination="filter0.cutoff", amount=16.0),
            ModRouteSpec(source="aftertouch", destination="filter0.cutoff", amount=17.0),
            ModRouteSpec(source="poly_aftertouch", destination="filter0.cutoff", amount=18.0),
            ModRouteSpec(source="env1", destination="filter0.cutoff", amount=19.0),
            ModRouteSpec(source="env2", destination="filter0.cutoff", amount=20.0),
            ModRouteSpec(source="env3", destination="filter0.cutoff", amount=21.0),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["source"] == [1, 0]  # mod_wheel
    assert data["ModSlot1"]["source"] == [33, 0]  # pitch_bend
    assert data["ModSlot2"]["source"] == [17, 0]  # key_track
    assert data["ModSlot3"]["source"] == [2, 0]  # env0
    assert data["ModSlot4"]["source"] == [21, 0]  # random1
    assert data["ModSlot5"]["source"] == [22, 0]  # random2
    assert data["ModSlot6"]["source"] == [59, 0]  # random_discrete
    assert data["ModSlot7"]["source"] == [18, 0]  # aftertouch
    assert data["ModSlot8"]["source"] == [19, 0]  # poly_aftertouch
    assert data["ModSlot9"]["source"] == [3, 0]  # env1
    assert data["ModSlot10"]["source"] == [4, 0]  # env2
    assert data["ModSlot11"]["source"] == [5, 0]  # env3

    extracted = extract_spec(data)
    sources = {r.amount: r.source for r in extracted.mod_routes}
    assert sources[10.0] == "mod_wheel"
    assert sources[11.0] == "pitch_bend"
    assert sources[12.0] == "key_track"
    assert sources[17.0] == "aftertouch"
    assert sources[18.0] == "poly_aftertouch"
    assert sources[19.0] == "env1"
    assert sources[20.0] == "env2"
    assert sources[21.0] == "env3"
    assert sources[13.0] == "env0"
    assert sources[14.0] == "random1"
    assert sources[15.0] == "random2"
    assert sources[16.0] == "random_discrete"


def test_mod_route_2026_07_29_note_family_probe_sources_round_trip(init_data):
    """release_velo/active_voices/voice_index/voice_mod1/voice_mod2 -- the 5
    remaining named "Note"-category sources this project had only ever seen
    in Serum's own source picker, confirmed live 2026-07-29 via the same
    direct-probe method (prompted by UN_PLACES_BA_Beyond using an
    unresolved source id, 38, on 3 of its real routes -- still not
    identified, NOT one of these 5, see docs/PARAMETER_SCHEMA.md §6)."""
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="release_velo", destination="filter0.cutoff", amount=22.0),
            ModRouteSpec(source="active_voices", destination="filter0.cutoff", amount=23.0),
            ModRouteSpec(source="voice_index", destination="filter0.cutoff", amount=24.0),
            ModRouteSpec(source="voice_mod1", destination="filter0.cutoff", amount=25.0),
            ModRouteSpec(source="voice_mod2", destination="filter0.cutoff", amount=26.0),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["source"] == [37, 0]  # release_velo
    assert data["ModSlot1"]["source"] == [55, 0]  # active_voices
    assert data["ModSlot2"]["source"] == [58, 0]  # voice_index
    assert data["ModSlot3"]["source"] == [56, 0]  # voice_mod1
    assert data["ModSlot4"]["source"] == [57, 0]  # voice_mod2

    extracted = extract_spec(data)
    sources = {r.amount: r.source for r in extracted.mod_routes}
    assert sources[22.0] == "release_velo"
    assert sources[23.0] == "active_voices"
    assert sources[24.0] == "voice_index"
    assert sources[25.0] == "voice_mod1"
    assert sources[26.0] == "voice_mod2"


def test_mod_route_2026_08_01_round4_probe_sources_round_trip(init_data):
    """note_on_alt/note_on_alt2/expr_pan/expr_timbre/expr_press/
    oscillator0-4 (self-mod)/filter0-1 (self-mod) -- 12 source names found by
    screenshotting every submenu of Serum 2's own MATRIX-tab source picker
    (round 4, 2026-08-01), closing essentially the entire remaining source-id
    gap in one probe file (only id 40 stays unresolved -- see
    docs/PARAMETER_SCHEMA.md §6)."""
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="note_on_alt", destination="filter0.cutoff", amount=1.0),
            ModRouteSpec(source="note_on_alt2", destination="filter0.cutoff", amount=2.0),
            ModRouteSpec(
                source="oscillator3", destination="filter0.cutoff", amount=3.0
            ),  # Noise OSC
            ModRouteSpec(source="oscillator0", destination="filter0.cutoff", amount=4.0),  # OSC A
            ModRouteSpec(source="oscillator1", destination="filter0.cutoff", amount=5.0),  # OSC B
            ModRouteSpec(source="oscillator2", destination="filter0.cutoff", amount=6.0),  # OSC C
            ModRouteSpec(source="oscillator4", destination="filter0.cutoff", amount=7.0),  # SUB OSC
            ModRouteSpec(source="filter0", destination="filter1.cutoff", amount=8.0),  # Filter 1
            ModRouteSpec(source="filter1", destination="filter0.cutoff", amount=9.0),  # Filter 2
            ModRouteSpec(source="expr_pan", destination="filter0.cutoff", amount=10.0),
            ModRouteSpec(source="expr_timbre", destination="filter0.cutoff", amount=11.0),
            ModRouteSpec(source="expr_press", destination="filter0.cutoff", amount=12.0),
        ],
    )
    data = apply_spec(init_data, spec)

    expected_ids = {
        "ModSlot0": 23,  # note_on_alt
        "ModSlot1": 24,  # note_on_alt2
        "ModSlot2": 20,  # oscillator3 (Noise OSC)
        "ModSlot3": 49,  # oscillator0 (OSC A)
        "ModSlot4": 50,  # oscillator1 (OSC B)
        "ModSlot5": 51,  # oscillator2 (OSC C)
        "ModSlot6": 52,  # oscillator4 (SUB OSC)
        "ModSlot7": 53,  # filter0 (Filter 1)
        "ModSlot8": 54,  # filter1 (Filter 2)
        "ModSlot9": 34,  # expr_pan
        "ModSlot10": 35,  # expr_timbre
        "ModSlot11": 36,  # expr_press
    }
    for slot, source_id in expected_ids.items():
        assert data[slot]["source"] == [source_id, 0]

    extracted = extract_spec(data)
    sources = {r.amount: r.source for r in extracted.mod_routes}
    assert sources[1.0] == "note_on_alt"
    assert sources[2.0] == "note_on_alt2"
    assert sources[3.0] == "oscillator3"
    assert sources[4.0] == "oscillator0"
    assert sources[5.0] == "oscillator1"
    assert sources[6.0] == "oscillator2"
    assert sources[7.0] == "oscillator4"
    assert sources[8.0] == "filter0"
    assert sources[9.0] == "filter1"
    assert sources[10.0] == "expr_pan"
    assert sources[11.0] == "expr_timbre"
    assert sources[12.0] == "expr_press"


def test_mod_route_lfo1_y_source_round_trip(init_data):
    """'lfo1_y' (id 40) -- the LAST of this project's originally-flagged
    unknown source ids, resolved 2026-08-01 by reading a real Factory
    preset's own MATRIX tab directly (BA - Sewer Bros.SerumPreset,
    ModSlot0: 'LFO 2 Y' -> Table Position). Presumed to be LFO slot 2's
    Y-axis output for a chaotic-attractor shape (Rossler/Lorenz) --
    confirmed for this one slot only, see docs/PARAMETER_SCHEMA.md §6."""
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="lfo1_y", destination="oscillator0.table_position", amount=57.95),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["source"] == [40, 0]

    extracted = extract_spec(data)
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["oscillator0.table_position"] == "lfo1_y"


def test_mod_route_fixed_source_round_trip(init_data):
    """'fixed' -- Serum's own MATRIX-tab name for source id 38, decoded in
    depth 2026-07-30 (see docs/PARAMETER_SCHEMA.md item 14). A constant
    modulation offset with no aux-macro pairing (subIndex=0) -- a full
    corpus survey found this is the overwhelmingly common real case (18/23,
    78%), matching what this write path always produces."""
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="fixed", destination="oscillator0.pitch", amount=-9.375),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["source"] == [38, 0]

    extracted = extract_spec(data)
    assert extracted.mod_routes[0].source == "fixed"
    assert extracted.mod_routes[0].amount == -9.375


def test_mod_route_aux_source_round_trip(init_data):
    """ModRouteSpec.aux_source/aux_inverted -- Serum's general 'Aux'/'Via'
    system, decoded 2026-07-30 via a 626-preset corpus survey (1276 real
    aux-paired routes across nearly every source family, not just 'fixed').
    source[1]/subIndex is a second, independent source id drawn from the
    exact same MOD_SOURCE_IDS space as the primary source."""
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(
                source="lfo0",
                destination="oscillator0.pitch",
                amount=51.0,
                bipolar=True,
                aux_source="mod_wheel",
            ),
            ModRouteSpec(
                source="env1",
                destination="filter0.cutoff",
                amount=64.0,
                aux_source="macro0",
                aux_inverted=True,
            ),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["source"] == [6, 1]  # lfo0 aux mod_wheel
    assert data["ModSlot1"]["source"] == [3, 25]  # env1 aux macro0
    assert data["ModSlot1"]["plainParams"]["kParamAuxInverted"] == 1.0

    extracted = extract_spec(data)
    routes_by_dest = {r.destination: r for r in extracted.mod_routes}
    assert routes_by_dest["oscillator0.pitch"].aux_source == "mod_wheel"
    assert routes_by_dest["oscillator0.pitch"].aux_inverted is False
    assert routes_by_dest["filter0.cutoff"].aux_source == "macro0"
    assert routes_by_dest["filter0.cutoff"].aux_inverted is True


def test_mod_route_no_aux_source_writes_zero_subindex(init_data):
    """aux_source=None (the default) must write subIndex=0, matching the
    'no aux' sentinel every ordinary (non-aux-paired) real route uses --
    no valid MOD_SOURCE_IDS value is 0, so this is unambiguous."""
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[ModRouteSpec(source="velocity", destination="filter0.cutoff", amount=30.0)],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["source"] == [16, 0]
    extracted = extract_spec(data)
    assert extracted.mod_routes[0].aux_source is None
    assert extracted.mod_routes[0].aux_inverted is False


def test_mod_routes_do_not_collide_with_existing_slots(init_data):
    init_data["ModSlot0"] = {
        "source": [99, 0],
        "destModuleID": 0,
        "destModuleParamID": 1,
        "destModuleParamName": "kParamVolume",
        "destModuleTypeString": "Oscillator",
        "plainParams": {"kParamAmount": 10.0},
    }
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[ModRouteSpec(source="lfo1", destination="filter0.cutoff", amount=10.0)],
    )
    data = apply_spec(init_data, spec)
    assert data["ModSlot0"]["source"] == [99, 0]  # untouched
    assert data["ModSlot1"]["source"] == [7, 0]  # lfo1, placed in the next free slot


def test_editing_a_mod_route_updates_it_in_place(init_data):
    """Regression test found live: editing an already-generated preset's
    route (same source+destination, new amount) must overwrite the
    existing ModSlot, not accumulate a second, additive one in a different
    free slot."""
    spec1 = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="lfo0", destination="filter0.cutoff", amount=15.0, bipolar=True)
        ],
    )
    data = apply_spec(init_data, spec1)

    spec2 = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="lfo0", destination="filter0.cutoff", amount=4.0, bipolar=True)
        ],
    )
    data = apply_spec(data, spec2)

    mod_slots = [
        (k, v)
        for k, v in data.items()
        if isinstance(k, str) and k.startswith("ModSlot") and isinstance(v, dict)
    ]
    routes_to_filter_cutoff = [
        v
        for _, v in mod_slots
        if v.get("destModuleTypeString") == "VoiceFilter"
        and v.get("destModuleParamName") == "kParamFreq"
    ]
    assert len(routes_to_filter_cutoff) == 1
    assert routes_to_filter_cutoff[0]["plainParams"]["kParamAmount"] == 4.0


def test_editing_a_mod_route_in_place_preserves_unmodeled_exotic_fields(init_data):
    """Found live 2026-07-30 via a VST3 binary string dump of ModSlot's
    full private param list: real mod routes can carry fields this project
    doesn't model at all (kParamSmoothRise/Fall, kParamAuxCurve,
    kParamCurveIn, etc, 0.04-3.2% of real routes per corpus survey).
    _build_modslot_entry used to build each ModSlot's plainParams fresh
    from scratch, silently discarding any such fields whenever
    edit_preset touched that exact route (even just to nudge its amount) --
    fixed to merge onto the existing slot instead, matching how every
    other module's plainParams already round-trips unmodeled real keys."""
    data = copy.deepcopy(init_data)
    data["ModSlot0"] = {
        "source": [6, 0],
        "destModuleID": 0,
        "destModuleParamID": 3,
        "destModuleParamName": "kParamFreq",
        "destModuleTypeString": "VoiceFilter",
        "plainParams": {
            "kParamAmount": 15.0,
            "kParamSmoothRise": 42.0,
            "kParamCurveIn": -12.5,
        },
    }

    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[ModRouteSpec(source="lfo0", destination="filter0.cutoff", amount=4.0)],
    )
    data = apply_spec(data, spec)

    fp = data["ModSlot0"]["plainParams"]
    assert fp["kParamAmount"] == 4.0
    assert fp["kParamSmoothRise"] == 42.0
    assert fp["kParamCurveIn"] == -12.5


def test_editing_one_route_does_not_disturb_a_different_existing_route(init_data):
    spec1 = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="lfo0", destination="filter0.cutoff", amount=15.0),
            ModRouteSpec(source="lfo1", destination="oscillator0.pan", amount=20.0),
        ],
    )
    data = apply_spec(init_data, spec1)

    spec2 = PresetSpec(
        name="X",
        description="",
        mod_routes=[ModRouteSpec(source="lfo0", destination="filter0.cutoff", amount=4.0)],
    )
    data = apply_spec(data, spec2)

    extracted = extract_spec(data)
    routes = {r.destination: r for r in extracted.mod_routes}
    assert routes["filter0.cutoff"].amount == 4.0
    assert routes["oscillator0.pan"].amount == 20.0  # untouched by the second edit


def test_unknown_mod_source_rejected(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[
            ModRouteSpec(source="release_velocity", destination="filter0.cutoff", amount=10.0)
        ],
    )
    with pytest.raises(ValueError, match="unknown mod source"):
        apply_spec(init_data, spec)


def test_unison_and_detune_are_applied(init_data):
    """Regression test: unison/detune were defined on OscillatorSpec but
    silently dropped by apply_spec (missing from _OSC_KEYS)."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, unison=6.0, detune=0.4)],
    )
    data = apply_spec(init_data, spec)
    params = data["Oscillator0"]["plainParams"]
    assert params["kParamUnison"] == 6.0
    assert type(params["kParamUnison"]) is float  # not a Python int -- see validator.py
    assert params["kParamDetune"] == 0.4


def test_noise_and_sub_slots_use_their_own_engine(init_data):
    """Regression test: slots 3 (Noise) and 4 (Sub) don't have a WTOsc
    sub-key in real Serum presets -- writing table_position/warp_amount
    there would inject a key Serum never produces."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(enabled=True),
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(enabled=True, noise_type="Pink"),
            OscillatorSpec(enabled=True, sub_shape="triangle"),
        ],
    )
    data = apply_spec(init_data, spec)

    assert "WTOsc3" not in data["Oscillator3"]
    assert data["Oscillator3"]["NoiseOsc3"]["plainParams"]["kParamNoiseType"] == "Pink"

    assert "WTOsc4" not in data["Oscillator4"]
    assert data["Oscillator4"]["SubOsc4"]["plainParams"]["kParamShape"] == "kTriangle"

    extracted = extract_spec(data)
    assert extracted.oscillators[3].noise_type == "Pink"
    assert extracted.oscillators[4].sub_shape == "triangle"


def test_no_int_leaks_into_any_plain_params(init_data):
    """Broader regression test for the whole class of bug behind the two
    tests above: every value written into a plainParams dict by apply_spec
    must be a float (or str/bool-as-float via validate_params), never a
    raw Python int -- Serum's CBOR parser needs doubles even for
    conceptually-integer fields."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(enabled=True, unison=6.0, octave=-2.0),
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(enabled=True, noise_type="White"),
            OscillatorSpec(enabled=True, sub_shape="saw"),
        ],
        filters=[FilterSpec(enabled=True, cutoff=0.5, resonance=20)],
        envelopes=[EnvelopeSpec(attack=0.1, decay=1, sustain=1, release=1)],
        fx_chain=[FxUnitSpec(type="FXDistortion", params={"kParamNumStages": 4})],
        mod_routes=[ModRouteSpec(source="lfo0", destination="filter0.cutoff", amount=10)],
    )
    data = apply_spec(init_data, spec)

    issues = scan_wire_types(data)
    assert not issues, "\n".join(str(i) for i in issues)


def test_warp_mode_and_wtosc_mod_destinations(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, warp_mode="sync", warp_amount=0.6)],
        mod_routes=[
            ModRouteSpec(
                source="lfo0", destination="oscillator0.table_position", amount=40.0, bipolar=True
            ),
            ModRouteSpec(source="macro0", destination="oscillator0.warp_amount", amount=20.0),
        ],
    )
    data = apply_spec(init_data, spec)

    wtosc_params = data["Oscillator0"]["WTOsc0"]["plainParams"]
    assert wtosc_params["kParamWarpMenu"] == "kSync"
    assert wtosc_params["kParamWarp"] == 0.6

    assert data["ModSlot0"]["destModuleTypeString"] == "WTOsc"
    assert data["ModSlot0"]["destModuleParamName"] == "kParamTablePos"
    assert data["ModSlot1"]["destModuleParamName"] == "kParamWarp"

    extracted = extract_spec(data)
    assert extracted.oscillators[0].warp_mode == "sync"
    routes = {r.destination: r for r in extracted.mod_routes}
    assert routes["oscillator0.table_position"].source == "lfo0"
    assert routes["oscillator0.warp_amount"].source == "macro0"


def test_second_warp_lane_round_trips(init_data):
    """warp_mode2/warp_amount2 -- a SECOND warp stage found live 2026-07-29:
    a real preset's primary oscillator used kFM_NOISE (primary) then
    kFilterLPF (secondary, taming it) -- missing this entirely made a
    recreation sound harsh/'8-bit' despite the primary warp matching. Unset
    (None) must not write kParamWarpMenu2 at all -- most oscillators only
    use one warp lane."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                warp_mode="kFM_NOISE",
                warp_amount=0.16,
                warp_mode2="filter_lpf",
                warp_amount2=0.56,
            ),
            OscillatorSpec(enabled=True),  # no second lane
        ],
    )
    data = apply_spec(init_data, spec)

    wt0 = data["Oscillator0"]["WTOsc0"]["plainParams"]
    assert wt0["kParamWarpMenu"] == "kFM_NOISE"
    assert wt0["kParamWarp"] == 0.16
    assert wt0["kParamWarpMenu2"] == "kFilterLPF"
    assert wt0["kParamWarp2"] == 0.56
    assert wt0["kParamXfadeMode"] == 1.0

    wt1 = data["Oscillator1"]["WTOsc1"]["plainParams"]
    assert "kParamWarpMenu2" not in wt1
    assert "kParamWarp2" not in wt1

    extracted = extract_spec(data)
    assert extracted.oscillators[0].warp_mode2 == "filter_lpf"
    assert extracted.oscillators[0].warp_amount2 == 0.56
    assert extracted.oscillators[1].warp_mode2 is None


def test_oscillator_phase_controls_written_only_when_set_and_round_trip(init_data):
    """kParamRandomPhase/kParamInitialPhase: absent means Serum's own
    default, which RANDOMIZES the start phase (measured 2026-12-13: two
    same-pitch layers varied up to 9 dB note to note) -- so unset must stay
    absent (not be written as 0.0), and an explicit 0.0 must be written."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(enabled=True, random_phase=0.0, initial_phase=0.0),
            OscillatorSpec(enabled=True, random_phase=0.0, initial_phase=90.0),
            OscillatorSpec(enabled=True),  # untouched: Serum's own default
        ],
    )
    data = apply_spec(init_data, spec)

    pp = [data[f"Oscillator{i}"][f"WTOsc{i}"]["plainParams"] for i in range(3)]
    assert pp[0]["kParamRandomPhase"] == 0.0
    assert pp[0]["kParamInitialPhase"] == 0.0
    assert pp[1]["kParamInitialPhase"] == 90.0
    assert "kParamRandomPhase" not in pp[2]
    assert "kParamInitialPhase" not in pp[2]
    assert scan_wire_types(data) == []

    extracted = extract_spec(data)
    assert extracted.oscillators[0].random_phase == 0.0
    assert extracted.oscillators[0].initial_phase == 0.0
    assert extracted.oscillators[1].initial_phase == 90.0
    assert extracted.oscillators[2].random_phase is None
    assert extracted.oscillators[2].initial_phase is None


def test_oscillator_phase_preserved_when_edit_leaves_it_unset(init_data):
    """A real preset's stored phase (e.g. Serum-saved RAND=0) must survive
    an edit that doesn't mention it -- unset never deletes it."""
    data = copy.deepcopy(init_data)
    data["Oscillator0"]["WTOsc0"]["plainParams"] = {"kParamRandomPhase": 0.0}
    data = apply_spec(
        data, PresetSpec(name="X", description="", oscillators=[OscillatorSpec(enabled=True)])
    )
    assert data["Oscillator0"]["WTOsc0"]["plainParams"]["kParamRandomPhase"] == 0.0


def test_warp_var2_round_trips_and_is_a_mod_destination(init_data):
    """kParamWarpVar2 -- a THIRD, separate warp-related float, distinct
    from kParamWarp2. Found live 2026-07-29 as a real, previously-invisible
    mod-matrix destination (lfo -> oscillator0.warp_var2) on the same real
    preset's primary oscillator -- confirmed destModuleParamID=4."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(enabled=True, warp_var2=0.5),
            OscillatorSpec(enabled=True),  # no warp_var2 at all
        ],
        mod_routes=[ModRouteSpec(source="lfo0", destination="oscillator0.warp_var2", amount=-28.0)],
    )
    data = apply_spec(init_data, spec)

    assert data["Oscillator0"]["WTOsc0"]["plainParams"]["kParamWarpVar2"] == 0.5
    assert "kParamWarpVar2" not in data["Oscillator1"]["WTOsc1"]["plainParams"]
    assert data["ModSlot0"]["destModuleTypeString"] == "WTOsc"
    assert data["ModSlot0"]["destModuleParamName"] == "kParamWarpVar2"
    assert data["ModSlot0"]["destModuleParamID"] == 4

    extracted = extract_spec(data)
    assert extracted.oscillators[0].warp_var2 == 0.5
    assert extracted.oscillators[1].warp_var2 is None
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["oscillator0.warp_var2"] == "lfo0"


def test_filter_stereo_env_hold_global_portamento(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        filters=[FilterSpec(enabled=True, stereo=40.0)],
        envelopes=[EnvelopeSpec(attack=0.01, hold=0.2, decay=1, sustain=1, release=1)],
        **{"global": GlobalSpec(portamento_time=0.3)},
    )
    data = apply_spec(init_data, spec)

    assert data["VoiceFilter0"]["plainParams"]["kParamStereo"] == 40.0
    assert data["Env0"]["plainParams"]["kParamHold"] == 0.2
    assert data["Global0"]["plainParams"]["kParamPortamentoTime"] == 0.3

    extracted = extract_spec(data)
    assert extracted.filters[0].stereo == 40.0
    assert extracted.envelopes[0].hold == 0.2
    assert extracted.global_.portamento_time == 0.3


def test_filter_var_key_track_wet_level_out_round_trip(init_data):
    """kParamVar/kParamKeyTrack/kParamWet/kParamLevelOut -- documented in
    schema.py but never wired into FilterSpec until found live 2026-07-29:
    a real comb-filter preset (var=65, key_track=on) sounded harsh/aliased
    when recreated with these left at 0/off, since 'Var' is comb spacing
    for that filter type -- not a minor knob."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[
            FilterSpec(
                enabled=True,
                type="comb",
                var=65.0,
                key_track=True,
                wet=80.0,
                level_out=0.6,
            )
        ],
    )
    data = apply_spec(init_data, spec)

    fp = data["VoiceFilter0"]["plainParams"]
    assert fp["kParamVar"] == 65.0
    assert fp["kParamKeyTrack"] == 1.0
    assert type(fp["kParamKeyTrack"]) is float
    assert fp["kParamWet"] == 80.0
    assert fp["kParamLevelOut"] == 0.6

    extracted = extract_spec(data)
    assert extracted.filters[0].var == 65.0
    assert extracted.filters[0].key_track is True
    assert extracted.filters[0].wet == 80.0
    assert extracted.filters[0].level_out == 0.6


def test_filter_default_wet_omitted_not_written_explicitly(init_data):
    """Same absent-means-100 pattern as FX units (see
    test_extract_spec_treats_absent_fx_wet_as_100_regardless_of_type) --
    confirmed live 2026-07-29 against UN_PLACES_PL_Dreams's real
    VoiceFilter0/1, neither of which has a kParamWet key at all despite
    both being fully wet. Writing it explicitly at 100.0 was the likely
    remaining cause of a persistent fuzzy/buzzy character."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[FilterSpec(type="comb", var=65.0)],
    )
    data = apply_spec(init_data, spec)

    fp = data["VoiceFilter0"]["plainParams"]
    assert "kParamWet" not in fp

    extracted = extract_spec(data)
    assert extracted.filters[0].wet == 100.0


def test_filter_default_level_out_omitted_not_written_explicitly(init_data):
    """Same presence-forces-the-DSP-stage pattern as kParamWet (see
    test_filter_default_wet_omitted_not_written_explicitly) -- found live
    2026-07-29 chasing a loudness (not tone) regression that survived the
    wet fix: UN_PLACES_PL_Dreams's real VoiceFilter0 has no kParamLevelOut
    key at all. Writing the schema default (0.5) explicitly measurably
    quieted that filter's output vs leaving it untouched."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[FilterSpec(type="comb", var=65.0)],
    )
    data = apply_spec(init_data, spec)

    fp = data["VoiceFilter0"]["plainParams"]
    assert "kParamLevelOut" not in fp

    extracted = extract_spec(data)
    assert extracted.filters[0].level_out == 0.5


def test_filter_default_drive_and_stereo_omitted_not_written_explicitly(init_data):
    """Same presence-forces-the-DSP-stage pattern as kParamWet/kParamLevelOut
    (see the two tests above) -- found live 2026-07-29 continuing the same
    loudness-regression hunt: UN_PLACES_PL_Dreams's real VoiceFilter0/1 never
    have kParamDrive or kParamStereo at all. A real-corpus survey found
    kParamStereo absent in 1162/1300 (89%) real filters -- the strongest skew
    of any VoiceFilter param besides wet/level_out."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[FilterSpec(type="comb", var=65.0)],
    )
    data = apply_spec(init_data, spec)

    fp = data["VoiceFilter0"]["plainParams"]
    assert "kParamDrive" not in fp
    assert "kParamStereo" not in fp

    extracted = extract_spec(data)
    assert extracted.filters[0].drive == 0.0
    assert extracted.filters[0].stereo == 50.0


def test_filter_default_resonance_and_var_omitted_not_written_explicitly(init_data):
    """Same presence-forces-the-DSP-stage pattern, found again 2026-07-29 on
    a SECOND real preset (UN_PLACES_BA_Beyond, generated one-shot to test
    whether the earlier Dreams fixes generalize): its real VoiceFilter1 has
    no kParamReso at all despite the extracted value matching the schema
    default (10.0) exactly. A real-corpus survey found kParamVar present in
    only 526/1302 (40%) real filters, and virtually never AT its own default
    (0.0) when present (2/526) -- unlike kParamFreq (cutoff), deliberately
    NOT included in this fix since it's present in 96% of real filters."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[FilterSpec(type="comb", stereo=30.0)],
    )
    data = apply_spec(init_data, spec)

    fp = data["VoiceFilter0"]["plainParams"]
    assert "kParamReso" not in fp
    assert "kParamVar" not in fp
    assert "kParamFreq" in fp

    extracted = extract_spec(data)
    assert extracted.filters[0].resonance == 10.0
    assert extracted.filters[0].var == 0.0


def test_filter_output_routing_unset_writes_no_routing_slot(init_data):
    """FilterSpec.output_routing=None (the default) must not touch
    RoutingSlot5/6 at all -- Serum's real default (parallel) is reached by
    absence, not by explicitly writing kRoutingDestMaster, now that
    fixtures/init_preset.SerumPreset's own fixture bug (RoutingSlot5 stuck
    on the cascade/'series' value) is fixed."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[FilterSpec(), FilterSpec()],
    )
    data = apply_spec(init_data, spec)

    assert data["RoutingSlot5"]["plainParams"] == "default"
    assert data["RoutingSlot6"]["plainParams"] == "default"

    extracted = extract_spec(data)
    assert extracted.filters[0].output_routing is None
    assert extracted.filters[1].output_routing is None


def test_filter_output_routing_series_and_parallel_round_trip(init_data):
    """RoutingSlot5/6 -- found live 2026-07-29 recreating two real presets
    that used opposite directions of this (Dreams: parallel; Beyond:
    series). filters[0]='series' cascades Filter 1 into Filter 2;
    filters[1]='parallel' keeps Filter 2 direct-to-output."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[
            FilterSpec(output_routing="series"),
            FilterSpec(output_routing="parallel"),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["RoutingSlot5"]["plainParams"] == {"kParamRoutingDest": "kRoutingDestFilter"}
    assert data["RoutingSlot6"]["plainParams"] == {"kParamRoutingDest": "kRoutingDestMaster"}

    extracted = extract_spec(data)
    assert extracted.filters[0].output_routing == "series"
    assert extracted.filters[1].output_routing == "parallel"


def test_filter_output_routing_both_series_rejected(init_data):
    """Both filters cascading into each other is a routing cycle Serum has
    no defined behavior for -- reject it outright rather than writing a
    silently broken preset."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[
            FilterSpec(output_routing="series"),
            FilterSpec(output_routing="series"),
        ],
    )
    with pytest.raises(ValueError, match="both.*'series'"):
        apply_spec(init_data, spec)


def test_oscillator_filter_routing_unset_writes_no_routing_slot(init_data):
    """Osc A with filter_routing/filter_balance=None (the default) must not
    touch RoutingSlot0 at all -- its real default (through the filters) is
    reached by absence, matching the real Dreams/Beyond recreations' own
    RoutingSlot0 ('default')."""
    spec = PresetSpec(name="X", description="", oscillators=[OscillatorSpec(enabled=True)])
    data = apply_spec(init_data, spec)

    assert data["RoutingSlot0"]["plainParams"] == "default"

    extracted = extract_spec(data)
    assert extracted.oscillators[0].filter_routing is None
    assert extracted.oscillators[0].filter_balance is None


def test_layered_oscillators_go_through_the_filter_by_default(init_data):
    """Absence means "through the filters" for Osc A only: on slots 1-4 it
    means "straight to the main output" (626 Factory presets never write
    Filter on slot 0 nor Master on slots 1-4, and rendering each slot alone
    agrees). So Filter has to be written for Osc B, Osc C and Noise, or
    those layers keep all their highs whatever the filter does. The Sub
    stays on Serum's default, which keeps the low end out of the filter."""
    oscillators = [OscillatorSpec(enabled=True) for _ in range(5)]
    oscillators[2].filter_balance = 40.0
    data = apply_spec(init_data, PresetSpec(name="X", description="", oscillators=oscillators))

    assert data["RoutingSlot0"]["plainParams"] == "default"
    assert data["RoutingSlot1"]["plainParams"] == {"kParamRoutingDest": "kRoutingDestFilter"}
    assert data["RoutingSlot2"]["plainParams"] == {
        "kParamRoutingDest": "kRoutingDestFilter",
        "kParamFilterBalance": 40.0,
    }
    assert data["RoutingSlot3"]["plainParams"] == {"kParamRoutingDest": "kRoutingDestFilter"}
    assert data["RoutingSlot4"]["plainParams"] == "default"

    extracted = extract_spec(data)
    assert [osc.filter_routing for osc in extracted.oscillators] == [
        None,
        "filter",
        "filter",
        "filter",
        "master",
    ]


def test_disabled_oscillator_writes_no_routing_slot(init_data):
    oscillators = [OscillatorSpec(enabled=i == 0) for i in range(5)]
    data = apply_spec(init_data, PresetSpec(name="X", description="", oscillators=oscillators))

    assert all(data[f"RoutingSlot{i}"]["plainParams"] == "default" for i in range(5))
    assert all(osc.filter_routing is None for osc in extract_spec(data).oscillators)


@pytest.mark.parametrize("routing", [None, "master"])
def test_editing_keeps_the_path_of_an_oscillator_already_on(init_data, routing):
    """An existing preset whose Osc B bypasses the filters (absent slot) must
    not be rerouted by an edit that is about something else."""
    base = copy.deepcopy(init_data)
    base["Oscillator1"]["plainParams"] = {"kParamEnable": 1.0, "kParamVolume": 0.5}
    oscillators = extract_spec(base).oscillators
    assert oscillators[1].filter_routing == "master"
    oscillators[1].filter_routing = routing
    oscillators[1].volume = 0.3
    spec = PresetSpec(name="X", description="", oscillators=oscillators)
    data = apply_spec(base, spec, only_changes=True)

    assert data["Oscillator1"]["plainParams"]["kParamVolume"] == 0.3
    assert data["RoutingSlot1"]["plainParams"] == "default"


def test_editing_can_send_an_existing_layer_through_the_filter(init_data):
    base = copy.deepcopy(init_data)
    base["Oscillator1"]["plainParams"] = {"kParamEnable": 1.0}
    oscillators = extract_spec(base).oscillators
    oscillators[1].filter_routing = "filter"
    spec = PresetSpec(name="X", description="", oscillators=oscillators)
    data = apply_spec(base, spec, only_changes=True)

    assert data["RoutingSlot1"]["plainParams"] == {"kParamRoutingDest": "kRoutingDestFilter"}


def test_oscillator_filter_routing_and_balance_round_trip(init_data):
    """RoutingSlot0-4 -- this oscillator's own routing choice, distinct from
    RoutingSlot5/6 (each filter's own output routing). Mirrors a real
    RoutingSlot2 patch used recreating UN_PLACES_PL_Dreams
    (kParamRoutingDest='kRoutingDestFilter', kParamFilterBalance=100.0)."""
    oscillators = [OscillatorSpec(enabled=True) for _ in range(5)]
    oscillators[1].filter_routing = "master"
    oscillators[2].filter_routing = "filter"
    oscillators[2].filter_balance = 100.0
    spec = PresetSpec(name="X", description="", oscillators=oscillators)
    data = apply_spec(init_data, spec)

    assert data["RoutingSlot0"]["plainParams"] == "default"
    assert data["RoutingSlot1"]["plainParams"] == {"kParamRoutingDest": "kRoutingDestMaster"}
    assert data["RoutingSlot2"]["plainParams"] == {
        "kParamRoutingDest": "kRoutingDestFilter",
        "kParamFilterBalance": 100.0,
    }

    extracted = extract_spec(data)
    assert extracted.oscillators[0].filter_routing is None
    assert extracted.oscillators[1].filter_routing == "master"
    assert extracted.oscillators[2].filter_routing == "filter"
    assert extracted.oscillators[2].filter_balance == 100.0


def test_fx_bus_sends_unset_write_no_routing_slot(init_data):
    """oscillators[].fx_bus1_send/fx_bus2_send and filters[].fx_bus1_send/
    fx_bus2_send=None (the default) must not touch RoutingSlot0-4/5-6 at
    all -- a genuine aux send, independent of filter_routing/output_routing,
    that's absent unless explicitly requested."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True)],
        filters=[FilterSpec()],
    )
    data = apply_spec(init_data, spec)

    assert data["RoutingSlot0"]["plainParams"] == "default"
    assert data["RoutingSlot5"]["plainParams"] == "default"


def test_fx_bus_sends_round_trip_on_oscillator_and_filter(init_data):
    """kParamFXBus1Level/kParamFXBus2Level on RoutingSlot0-4 (oscillator aux
    send) and RoutingSlot5/6 (filter aux send) -- distinct from
    kParamRoutingDest's main destination, see GLOBAL_PARAMS['kParamFXBus1Vol']
    for the bus's own aggregate level."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, fx_bus1_send=25.0, fx_bus2_send=10.0)],
        filters=[FilterSpec(fx_bus1_send=50.0)],
    )
    data = apply_spec(init_data, spec)

    assert data["RoutingSlot0"]["plainParams"] == {
        "kParamFXBus1Level": 25.0,
        "kParamFXBus2Level": 10.0,
    }
    assert data["RoutingSlot5"]["plainParams"] == {"kParamFXBus1Level": 50.0}

    extracted = extract_spec(data)
    assert extracted.oscillators[0].fx_bus1_send == 25.0
    assert extracted.oscillators[0].fx_bus2_send == 10.0
    assert extracted.filters[0].fx_bus1_send == 50.0
    assert extracted.filters[0].fx_bus2_send is None


def test_global_fx_bus_volumes_and_direct_volume_round_trip(init_data):
    """GlobalSpec.fx_bus1_volume/fx_bus2_volume/direct_volume -- the
    aggregate-level counterparts to each RoutingSlot's own per-source aux
    send, found live 2026-07-30 via a VST3 binary string dump. Unset (the
    default) writes nothing, matching Serum's real absent-state default."""
    spec = PresetSpec(
        name="X",
        description="",
        **{"global": GlobalSpec(fx_bus1_volume=1.5, fx_bus2_volume=0.8, direct_volume=0.3)},
    )
    data = apply_spec(init_data, spec)

    global_pp = data["Global0"]["plainParams"]
    assert global_pp["kParamFXBus1Vol"] == 1.5
    assert global_pp["kParamFXBus2Vol"] == 0.8
    assert global_pp["kParamDirectVol"] == 0.3

    extracted = extract_spec(data)
    assert extracted.global_.fx_bus1_volume == 1.5
    assert extracted.global_.fx_bus2_volume == 0.8
    assert extracted.global_.direct_volume == 0.3


def test_global_fx_bus_destinations_round_trip(init_data):
    """GlobalSpec.fx_bus1_destination/fx_bus2_destination -- decoded
    2026-07-30 via a 626-preset corpus survey: kParamFXBus1Dest/2Dest only
    ever took values 1.0 or 2.0 in real content, the same meaning as
    RoutingSlot's kParamRoutingDest (Master/Direct) but stored as a raw
    float ordinal here, NOT the string enum RoutingSlot uses -- confirmed
    directly against real Factory CBOR. Unset (the default) writes nothing."""
    spec = PresetSpec(
        name="X",
        description="",
        **{"global": GlobalSpec(fx_bus1_destination="master", fx_bus2_destination="direct")},
    )
    data = apply_spec(init_data, spec)

    global_pp = data["Global0"]["plainParams"]
    assert global_pp["kParamFXBus1Dest"] == 1.0
    assert global_pp["kParamFXBus2Dest"] == 2.0

    extracted = extract_spec(data)
    assert extracted.global_.fx_bus1_destination == "master"
    assert extracted.global_.fx_bus2_destination == "direct"


def test_editing_an_lfo_preserves_its_hand_drawn_curve_data(init_data):
    """LFO{i}.curveData -- decoded 2026-07-30 via a full-corpus structural
    survey (3051 real curve structures across LFO/ModSlot/SpectralOsc/WTOsc/
    FXRack, 99.7% consistent): a point-based curve, `len(xVals) ==
    len(yVals) == len(curveVals) == numPoints + 1`, x always spans exactly
    [0.0, 1.0] and is monotonically increasing -- the same format used
    throughout Serum's point-curve editors. This is the format that was
    completely unknown when a real preset (UN_PLACES_ARP_120_Galaxy) with a
    S&H-shaped LFO proved unrecreatable (see docs/PARAMETER_SCHEMA.md item
    4) -- not yet wired into LfoSpec for GENERATING new curves (the exact
    curveVals tension semantics aren't independently confirmed), but this
    locks in that editing an LFO with a real hand-drawn curve via
    apply_spec doesn't silently destroy it, since apply_spec only ever
    touches the LFO's own `plainParams`, never its `curveData` sibling
    key."""
    init_data["LFO0"] = {
        "plainParams": {"kParamRate": 0.25},
        "curveData": {
            "numPoints": 3,
            "xVals": [0.0, 0.3, 0.7, 1.0],
            "yVals": [0.5, 0.9, 0.1, 0.5],
            "curveVals": [0.5, 0.5, 0.5, 0.5],
        },
    }
    spec = PresetSpec(name="X", description="", lfos=[LfoSpec(rate=0.5)])

    data = apply_spec(init_data, spec)

    assert data["LFO0"]["curveData"] == init_data["LFO0"]["curveData"]
    assert data["LFO0"]["plainParams"]["kParamRate"] == 0.5


def test_lfo_default_rate_and_beat_sync_omitted_not_written_explicitly(init_data):
    """kParamRate=0.0 is a literal 0Hz freeze, not a neutral value -- found
    live 2026-07-29 (UN_PLACES_BA_Beyond): its real LFO0 has neither
    kParamRate nor kParamBeatSync at all, yet a user-provided screenshot
    (note held) showed it visibly moving in BPM-synced mode ("1/4"). The
    generated version, with both explicitly written at their LfoSpec
    defaults (rate=0.0, beat_sync=False), was frozen in free-Hz mode
    instead. Omitting both when at those defaults lets Serum fall back to
    its own real (beat-synced) default -- the exact Hz/BPM rate encoding
    remains undecoded (see LFO_PARAMS["kParamRate"]), sidestepped rather
    than guessed."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[LfoSpec(smooth=1.5)],
    )
    data = apply_spec(init_data, spec)

    fp = data["LFO0"]["plainParams"]
    assert "kParamRate" not in fp
    assert "kParamBeatSync" not in fp
    assert fp["kParamSmooth"] == 1.5

    extracted = extract_spec(data)
    assert extracted.lfos[0].rate == 0.0
    # None (genuinely absent), not False -- LfoSpec.beat_sync is a 3-state
    # bool | None; False now means "explicitly free-Hz", distinct from
    # "untouched" (None). See LfoSpec.beat_sync's docstring for the
    # 2026-08-01 fix (a plain bool here made free-Hz mode unreachable).
    assert extracted.lfos[0].beat_sync is None


def test_lfo_beat_sync_false_writes_explicitly_for_real_free_hz_mode(init_data):
    """The 2026-08-01 fix: beat_sync=False (explicit) must actually WRITE
    kParamBeatSync=False, not get silently omitted like the untouched
    (None) case above -- otherwise free-Hz mode is unreachable through
    PresetSpec at all. Found live: a user manually turning a calibration
    preset's RATE knob saw it read 'BPM'/a note fraction instead of Hz,
    even though the spec had passed beat_sync=False -- because it was a
    plain bool defaulting to False, indistinguishable from 'not set'."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[LfoSpec(rate=20.0, mode="Free", beat_sync=False)],
    )
    data = apply_spec(init_data, spec)

    fp = data["LFO0"]["plainParams"]
    # validate_params normalizes bool-kind params to CBOR-safe 0.0/1.0
    # floats in place -- same convention as every other bool param here
    # (e.g. kParamMono/kParamDotted elsewhere in this file), not special to
    # beat_sync.
    assert fp["kParamBeatSync"] == 0.0
    assert fp["kParamRate"] == 20.0

    extracted = extract_spec(data)
    assert extracted.lfos[0].beat_sync is False


def test_lfo_curve_writes_inverted_y_and_required_display_fields(init_data):
    """LfoSpec.curve -- generatable since 2026-08-01, decoded via ground-
    truth reverse calibration (see docs/PARAMETER_SCHEMA.md item 4): the
    user hand-drew a known shape in real Serum, saved it, and this project
    read back the raw curveData Serum itself wrote. Confirmed Serum's own
    storage is Y-axis INVERTED (0.0=top, 1.0=bottom) -- LfoCurvePointSpec
    uses the natural convention (0.0=bottom, 1.0=top), inverted here.
    curveDisplayName='Custom' + pathData={} are also required or Serum
    silently ignores curveData and shows an empty graph -- found comparing
    a real preset's full raw LFO0 dict against what this project wrote."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[
            LfoSpec(
                mode="Free",
                curve=[
                    LfoCurvePointSpec(x=0.0, y=0.1, tension=0.5),
                    LfoCurvePointSpec(x=0.3, y=0.9, tension=0.2),
                    LfoCurvePointSpec(x=1.0, y=0.3, tension=0.8),
                ],
            )
        ],
    )
    data = apply_spec(init_data, spec)

    lfo0 = data["LFO0"]
    assert lfo0["curveDisplayName"] == "Custom"
    assert lfo0["pathData"] == {}
    cd = lfo0["curveData"]
    assert cd["numPoints"] == 2
    assert cd["xVals"] == [0.0, 0.3, 1.0]
    # yVals is Y-INVERTED relative to LfoCurvePointSpec.y (1 - y)
    assert cd["yVals"] == pytest.approx([0.9, 0.1, 0.7])
    assert cd["curveVals"] == [0.5, 0.2, 0.8]

    extracted = extract_spec(data)
    ex_curve = extracted.lfos[0].curve
    assert [p.x for p in ex_curve] == pytest.approx([0.0, 0.3, 1.0])
    assert [p.y for p in ex_curve] == pytest.approx([0.1, 0.9, 0.3])
    assert [p.tension for p in ex_curve] == pytest.approx([0.5, 0.2, 0.8])


def test_lfo_curve_2point_falling_rejected(init_data):
    """A confirmed real Serum rendering bug (docs/PARAMETER_SCHEMA.md item
    4): a 2-point curve whose 2nd point is LOWER than its 1st (natural
    terms) renders as a blank/inert graph -- raise instead of silently
    shipping a preset that loads fine but does nothing audible."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[
            LfoSpec(
                curve=[
                    LfoCurvePointSpec(x=0.0, y=0.9),
                    LfoCurvePointSpec(x=1.0, y=0.1),
                ]
            )
        ],
    )
    with pytest.raises(ValueError, match="must be RISING"):
        apply_spec(init_data, spec)


def test_lfo_curve_2point_rising_accepted(init_data):
    """The safe direction of the same 2-point bug above -- a rising 2-point
    curve is fine."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[LfoSpec(curve=[LfoCurvePointSpec(x=0.0, y=0.1), LfoCurvePointSpec(x=1.0, y=0.9)])],
    )
    data = apply_spec(init_data, spec)
    assert data["LFO0"]["curveData"]["yVals"] == pytest.approx([0.9, 0.1])


@pytest.mark.parametrize(
    "bad_curve,match",
    [
        ([LfoCurvePointSpec(x=0.0, y=0.5)], "at least 2 points"),
        (
            [LfoCurvePointSpec(x=0.1, y=0.1), LfoCurvePointSpec(x=1.0, y=0.9)],
            r"\[0\]\.x must be 0\.0",
        ),
        (
            [LfoCurvePointSpec(x=0.0, y=0.1), LfoCurvePointSpec(x=0.9, y=0.9)],
            r"\[-1\]\.x must be 1\.0",
        ),
        (
            [
                LfoCurvePointSpec(x=0.0, y=0.1),
                LfoCurvePointSpec(x=0.5, y=0.5),
                LfoCurvePointSpec(x=0.3, y=0.7),
                LfoCurvePointSpec(x=1.0, y=0.9),
            ],
            "non-decreasing",
        ),
    ],
)
def test_lfo_curve_invalid_shapes_rejected(init_data, bad_curve, match):
    """The other real-corpus invariants (99.7%/3051-sample survey, see
    docs/PARAMETER_SCHEMA.md item 4): x[0]=0.0, x[-1]=1.0, non-decreasing
    (truly out-of-order/backwards x, not just a duplicate -- see the
    duplicate-x test below) -- reject rather than silently write a
    malformed curve."""
    spec = PresetSpec(name="X", description="", lfos=[LfoSpec(curve=bad_curve)])
    with pytest.raises(ValueError, match=match):
        apply_spec(init_data, spec)


def test_lfo_curve_duplicate_x_accepted_for_a_vertical_step(init_data):
    """Found live 2026-08-01 recreating a real preset (Galaxy): a duplicate
    x (e.g. two points both at x=0.5) is a real, deliberate Serum
    construct -- an instant vertical step, not corruption -- used to build
    stepped/square-ish shapes from otherwise-flat segments. Only truly
    backwards x (see the parametrized test above) is rejected."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[
            LfoSpec(
                curve=[
                    LfoCurvePointSpec(x=0.0, y=0.5),
                    LfoCurvePointSpec(x=0.5, y=0.5),
                    LfoCurvePointSpec(x=0.5, y=0.9),
                    LfoCurvePointSpec(x=1.0, y=0.9),
                ]
            )
        ],
    )
    data = apply_spec(init_data, spec)
    assert data["LFO0"]["curveData"]["xVals"] == [0.0, 0.5, 0.5, 1.0]


def test_lfo_default_delay_rise_mono_swing_dotted_triplets_rate10x_omitted(init_data):
    """Same pattern, generalized to the rest of _LFO_KEYS -- found live
    2026-07-29 continuing the same investigation (the LFO still wasn't
    right after the rate/beat_sync fix alone): a real-corpus survey found
    every other _LFO_KEYS entry overwhelmingly absent when untouched too
    (kParamDelay 99%, kParamRise 96%, kParamMono 98%, kParamSwing 99%,
    kParamDotted/kParamTriplets/kParamRate10x 83-85%), so this project was
    still forcing 7 more DSP-stage computations at their own defaults."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[LfoSpec(smooth=1.5)],
    )
    data = apply_spec(init_data, spec)

    fp = data["LFO0"]["plainParams"]
    for key in (
        "kParamDelay",
        "kParamRise",
        "kParamMono",
        "kParamSwing",
        "kParamDotted",
        "kParamTriplets",
        "kParamRate10x",
    ):
        assert key not in fp, key
    assert fp["kParamSmooth"] == 1.5
    assert fp["kParamMode"] == "Free"

    extracted = extract_spec(data)
    lfo = extracted.lfos[0]
    assert lfo.delay == 0.0
    assert lfo.rise == 0.0
    assert lfo.mono is False
    assert lfo.swing == 0.0
    assert lfo.dotted is False
    assert lfo.triplets is False
    assert lfo.rate10x is False


def test_sub_osc_default_shape_omitted_not_written_explicitly(init_data):
    """kParamShape (SubOsc4) -- found live 2026-07-30 isolating oscillators
    solo on UN_PLACES_BA_Beyond: the Sub layer had harsh/piercing highs not
    present in the real preset. Its real SubOsc4 has no kParamShape at all;
    a real-corpus survey found this key absent in ALL 896 real SubOsc4
    modules surveyed (0% presence -- the most extreme skew found this
    session), yet `serum-mcp` always wrote the schema default ('saw',
    harmonically bright) explicitly. Only an explicit non-default request
    (e.g. 'square') should still write the key."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(enabled=True, sub_shape="saw"),
        ],
    )
    data = apply_spec(init_data, spec)

    sp = data["Oscillator4"]["SubOsc4"]["plainParams"]
    assert "kParamShape" not in sp

    extracted = extract_spec(data)
    assert extracted.oscillators[4].sub_shape == "saw"

    spec2 = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(),
            OscillatorSpec(enabled=True, sub_shape="square"),
        ],
    )
    data2 = apply_spec(init_data, spec2)
    sp2 = data2["Oscillator4"]["SubOsc4"]["plainParams"]
    assert sp2["kParamShape"] == "kSquare"


def test_oscillator_default_octave_pitch_fine_volume_pan_unison_detune_omitted(init_data):
    """Same presence-forces-the-DSP-stage pattern, generalized to the rest
    of _OSC_KEYS -- found live 2026-07-30 continuing the same investigation
    (user noticed Osc A's LEVEL knob read 75%/-5dB on the real preset vs
    87%/-2.5dB on the recreation): Osc A's real kParamVolume is absent
    entirely, not just at this field's own schema default (0.75) -- writing
    it explicitly is NOT the audibly-transparent "same value" the raw
    number implies. A real-corpus survey found every other _OSC_KEYS entry
    similarly majority-absent when untouched (kParamOctave 66%, kParamPitch
    95%, kParamFine 90%, kParamPan 91%, kParamUnison 78%, kParamDetune
    72%)."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True)],
    )
    data = apply_spec(init_data, spec)

    op = data["Oscillator0"]["plainParams"]
    for key in (
        "kParamOctave",
        "kParamPitch",
        "kParamFine",
        "kParamVolume",
        "kParamPan",
        "kParamUnison",
        "kParamDetune",
    ):
        assert key not in op, key
    assert op["kParamEnable"] == 1.0

    extracted = extract_spec(data)
    osc = extracted.oscillators[0]
    assert osc.octave == 0.0
    assert osc.semitone == 0.0
    assert osc.fine == 0.0
    assert osc.volume == 0.75
    assert osc.pan == 0.0
    assert osc.unison == 1.0
    assert osc.detune == 0.0


def test_oscillator_semitone_round_trips(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, semitone=-7.0)],
    )
    data = apply_spec(init_data, spec)

    assert data["Oscillator0"]["plainParams"]["kParamPitch"] == -7.0

    extracted = extract_spec(data)
    assert extracted.oscillators[0].semitone == -7.0


def test_oscillator_fine_round_trips(init_data):
    """kParamFine -- cents-level micro-tuning, distinct from both octave and
    semitone. Found live 2026-07-29 comparing a recreation's Osc A/B
    byte-for-byte against a real preset: both used this (-3/+4 cents) and
    it had never been exposed as a settable base value, only as a mod
    destination."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, fine=-3.08)],
    )
    data = apply_spec(init_data, spec)

    assert data["Oscillator0"]["plainParams"]["kParamFine"] == -3.08

    extracted = extract_spec(data)
    assert extracted.oscillators[0].fine == -3.08


def test_envelope_curve_shapes_round_trip(init_data):
    """kParamCurve1/2/3 -- found live 2026-07-29, present on 97% of all
    real envelopes surveyed (3242/3333) -- effectively always set, not an
    optional/rare field."""
    spec = PresetSpec(
        name="X",
        description="",
        envelopes=[
            EnvelopeSpec(
                attack=0.01,
                decay=1,
                sustain=1,
                release=1,
                attack_curve=40.0,
                decay_curve=60.0,
                release_curve=58.1,
            )
        ],
    )
    data = apply_spec(init_data, spec)

    ep = data["Env0"]["plainParams"]
    assert ep["kParamCurve1"] == 40.0
    assert ep["kParamCurve2"] == 60.0
    assert ep["kParamCurve3"] == 58.1

    extracted = extract_spec(data)
    assert extracted.envelopes[0].attack_curve == 40.0
    assert extracted.envelopes[0].decay_curve == 60.0
    assert extracted.envelopes[0].release_curve == 58.1


def test_global_limit_same_note_polyphony_round_trips(init_data):
    """kParamLimitSameNotePolyphony -- found live 2026-07-29, present on
    39% of real Global0 slots surveyed (always True when present)."""
    spec = PresetSpec(
        name="X",
        description="",
        **{"global": GlobalSpec(limit_same_note_polyphony=True)},
    )
    data = apply_spec(init_data, spec)

    gp = data["Global0"]["plainParams"]
    assert gp["kParamLimitSameNotePolyphony"] == 1.0
    assert type(gp["kParamLimitSameNotePolyphony"]) is float

    extracted = extract_spec(data)
    assert extracted.global_.limit_same_note_polyphony is True


def test_global_default_fields_omitted_2026_08_01(init_data):
    """kParamMonoToggle/kParamPolyCount/kParamLimitSameNotePolyphony/
    kParamPortamentoTime -- found live 2026-08-01 recreating a real preset
    (Galaxy): this project always wrote these 4 explicitly at their
    GlobalSpec schema default, but a 626-preset corpus survey found them
    majority-ABSENT in real content (19-33% presence) -- unlike
    kParamMasterVolume (91% presence, stays always-explicit)."""
    spec = PresetSpec(name="X", description="", **{"global": GlobalSpec()})
    data = apply_spec(init_data, spec)

    gp = data["Global0"]["plainParams"]
    assert "kParamMasterVolume" in gp
    assert "kParamMonoToggle" not in gp
    assert "kParamPolyCount" not in gp
    assert "kParamLimitSameNotePolyphony" not in gp
    assert "kParamPortamentoTime" not in gp


def test_global_second_field_batch_2026_08_05_round_trip(init_data):
    """15 more Global0 fields found 2026-08-05 in a full key audit (same
    technique/prompt as ArpSpec's 2026-08-05 batch). 3 (s1_compatibility/
    global_tuning/oversampling) were also confirmed against a real Serum
    GLOBAL-tab screenshot. voice_priority has no ParamDef (see the
    schema.py comment above kParamVoicePriority) so is unvalidated."""
    spec = PresetSpec(
        name="X",
        description="",
        **{
            "global": GlobalSpec(
                bend_range_up=24.0,
                bend_range_down=-12.0,
                legato=True,
                porta_always=True,
                porta_scaled=True,
                portamento_curve=50.0,
                swing=55.0,
                swing_div=2.0,
                transpose=-12.0,
                global_tuning=432.0,
                oversampling=2.0,
                s1_compatibility=True,
                use_ultra_on_render=True,
                voice_priority="Low",
                note_latch=True,
                voice_amp=0.43,
            )
        },
    )
    data = apply_spec(init_data, spec)
    gp = data["Global0"]["plainParams"]
    assert gp["kParamBendRangeUp"] == 24.0
    assert gp["kParamBendRangeDn"] == -12.0
    assert gp["kParamLegato"] == 1.0
    assert gp["kParamPortaAlways"] == 1.0
    assert gp["kParamPortaScaled"] == 1.0
    assert gp["kParamPortamentoCurve"] == 50.0
    assert gp["kParamSwing"] == 55.0
    assert gp["kParamSwingDiv"] == 2.0
    assert gp["kParamTranspose"] == -12.0
    assert gp["kParamGlobalTuning"] == 432.0
    assert gp["kParamOversampling"] == 2.0
    assert gp["kParamS1Compatibility"] == 1.0
    assert gp["kParamUseUltraOnRender"] == 1.0
    assert gp["kParamVoicePriority"] == "Low"
    assert gp["kParamNoteLatch"] == 1.0
    assert gp["kParamVoiceAmp"] == 0.43

    extracted = extract_spec(data)
    g = extracted.global_
    assert g.bend_range_up == 24.0
    assert g.bend_range_down == -12.0
    assert g.legato is True
    assert g.porta_always is True
    assert g.porta_scaled is True
    assert g.portamento_curve == 50.0
    assert g.swing == 55.0
    assert g.swing_div == 2.0
    assert g.transpose == -12.0
    assert g.global_tuning == 432.0
    assert g.oversampling == 2.0
    assert g.s1_compatibility is True
    assert g.use_ultra_on_render is True
    assert g.voice_priority == "Low"
    assert g.note_latch is True
    assert g.voice_amp == 0.43


def test_global_second_field_batch_unset_omitted(init_data):
    spec = PresetSpec(name="X", description="", **{"global": GlobalSpec()})
    data = apply_spec(init_data, spec)
    gp = data["Global0"]["plainParams"]
    for key in (
        "kParamBendRangeUp",
        "kParamBendRangeDn",
        "kParamLegato",
        "kParamPortaAlways",
        "kParamPortaScaled",
        "kParamPortamentoCurve",
        "kParamSwing",
        "kParamSwingDiv",
        "kParamTranspose",
        "kParamGlobalTuning",
        "kParamOversampling",
        "kParamS1Compatibility",
        "kParamUseUltraOnRender",
        "kParamVoicePriority",
        "kParamNoteLatch",
        "kParamVoiceAmp",
    ):
        assert key not in gp, key


def test_lfo_smooth_omitted_at_default_2026_08_01(init_data):
    """kParamSmooth -- found live 2026-08-01 recreating Galaxy: its unused
    LFOs lacked it entirely, and a 2652-slot corpus survey confirmed 94%
    absence (previously excluded from the omit table for lack of
    evidence)."""
    spec = PresetSpec(name="X", description="", lfos=[LfoSpec(smooth=0.0)])
    data = apply_spec(init_data, spec)
    assert "kParamSmooth" not in data["LFO0"]["plainParams"]

    spec2 = PresetSpec(name="X", description="", lfos=[LfoSpec(smooth=25.0)])
    data2 = apply_spec(init_data, spec2)
    assert data2["LFO0"]["plainParams"]["kParamSmooth"] == 25.0


def test_env_hold_omitted_at_default_2026_08_01(init_data):
    """kParamHold -- found live 2026-08-01 recreating Galaxy: a 2504-slot
    corpus survey found it present only 4% of the time, unlike the other 4
    ADSR keys (37-52%, too ambiguous to touch)."""
    spec = PresetSpec(name="X", description="", envelopes=[EnvelopeSpec(hold=0.0)])
    data = apply_spec(init_data, spec)
    assert "kParamHold" not in data["Env0"]["plainParams"]
    # the other 4 ADSR keys still always write explicitly, unaffected
    assert "kParamAttack" in data["Env0"]["plainParams"]


def test_extract_spec_round_trips_fxsplit_as_an_ordinary_flat_fx_unit(init_data):
    """FXSplit/FXSplit3/FXSplitMS -- decoded 2026-07-30 (see
    docs/PARAMETER_SCHEMA.md item 5): despite once being assumed to need a
    nested/recursive FxUnitSpec, they turned out to have an ORDINARY flat
    plainParams dict, no different from any other FX type. Whether the
    kParamModuleCount1/2/(3) entries actually match the following units'
    real intent isn't validated here (same trust level as any other
    free-form field) -- extract_spec just reports what's really there."""
    data = copy.deepcopy(init_data)
    data["FXRack0"] = {
        "FX": [
            {"FXEQ": {"plainParams": {"kParamWet": 100.0}}, "type": 7},
            {
                "FXSplit": {"plainParams": {"kParamFreq": 500.0, "kParamModuleCount2": 3.0}},
                "type": 13,
            },
            {"FXDelay": {"plainParams": {"kParamWet": 25.0}}, "type": 4},
        ]
    }

    spec = extract_spec(data)

    assert [fx.type for fx in spec.fx_chain] == ["FXEQ", "FXSplit", "FXDelay"]
    assert spec.fx_chain[1].params == {"kParamFreq": 500.0, "kParamModuleCount2": 3.0}
    assert count_unmodeled_fx_units(data) == 0


def test_extract_spec_skips_genuinely_unknown_fx_types_without_crashing(init_data):
    """A real FX type ID this project has never seen/modeled at all (not one
    of the 16 known FX_TYPE_IDS) -- extract_spec must skip it gracefully,
    not raise a raw KeyError, and count_unmodeled_fx_units must surface
    that something was dropped."""
    data = copy.deepcopy(init_data)
    data["FXRack0"] = {
        "FX": [
            {"FXEQ": {"plainParams": {"kParamWet": 100.0}}, "type": 7},
            {"SomeFutureFXType": {"plainParams": {}}, "type": 255},
            {"FXDelay": {"plainParams": {"kParamWet": 25.0}}, "type": 4},
        ]
    }

    spec = extract_spec(data)

    assert [fx.type for fx in spec.fx_chain] == ["FXEQ", "FXDelay"]
    assert count_unmodeled_fx_units(data) == 0


def test_extract_spec_treats_absent_fx_wet_as_100_regardless_of_type(init_data):
    """Found live 2026-07-29: kParamWet absent means fully wet (100.0) for
    every FX type -- a 100% consistent pattern, not per-type. extract_spec
    used to fall back to each FX_PARAMS type's own schema default (e.g.
    FXDelay's 30.0, only what's typically OBSERVED when present) instead,
    silently misreporting untouched wet knobs on round-trip."""
    data = copy.deepcopy(init_data)
    data["FXRack0"] = {
        "FX": [
            {"FXDelay": {"plainParams": {"kParamFeedback": 10.0}}, "type": 4},
        ]
    }

    spec = extract_spec(data)

    assert spec.fx_chain[0].type == "FXDelay"
    assert spec.fx_chain[0].wet == 100.0


def test_count_unmodeled_fx_units_zero_for_a_normal_preset(init_data):
    assert count_unmodeled_fx_units(init_data) == 0


def test_extract_spec_handles_modslot_with_default_sentinel_plainparams(init_data):
    data = copy.deepcopy(init_data)
    # Same "default" string sentinel pattern as VoiceFilter0/1 and the FX
    # crash above, found live on a real Factory preset's ModSlot -- must not
    # crash (it used to, with a raw AttributeError), and should fall back
    # to amount=0.0/bipolar=False rather than fabricating anything else.
    data["ModSlot0"] = {
        "source": [6, 0],  # lfo0
        "destModuleTypeString": "VoiceFilter",
        "destModuleID": 0,
        "destModuleParamName": "kParamFreq",
        "plainParams": "default",
    }

    spec = extract_spec(data)

    assert len(spec.mod_routes) == 1
    assert spec.mod_routes[0].source == "lfo0"
    assert spec.mod_routes[0].destination == "filter0.cutoff"
    assert spec.mod_routes[0].amount == 0.0
    assert spec.mod_routes[0].bipolar is False


def test_arp_writes_arp0_and_arpclip0(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        arp=ArpSpec(
            shape="chord",
            rate=0.3,
            gate=90.0,
            dotted=True,
            transpose_shift=12.0,
            transpose_shape="converge",
        ),
    )
    data = apply_spec(init_data, spec)

    assert data["Arp0"]["plainParams"]["kParamEnabled"] == 1.0
    clip = data["ArpClip0"]["plainParams"]
    assert clip["kParamShape"] == "Chord"
    assert clip["kParamRate"] == 0.3
    assert clip["kParamGate"] == 90.0
    assert clip["kParamDotted"] == 1.0
    assert "kParamTriplets" not in clip  # False -- omitted, matching real content
    assert clip["kParamTransposeShift"] == 12.0
    assert clip["kParamTransposeShape"] == "Converge"

    extracted = extract_spec(data)
    assert extracted.arp is not None
    assert extracted.arp.enabled is True
    assert extracted.arp.shape == "chord"
    assert extracted.arp.rate == 0.3
    assert extracted.arp.gate == 90.0
    assert extracted.arp.dotted is True
    assert extracted.arp.triplets is False
    assert extracted.arp.transpose_shift == 12.0
    assert extracted.arp.transpose_shape == "converge"


def test_arp_playback_fields_2026_08_04_round_trip(init_data):
    """The 8 ArpClip params found live 2026-08-04 diagnosing a real 'ARP
    range doesn't match, gate never evolves' report -- previously only
    known as mod-matrix DESTINATIONS (some of them), never as static
    fields at all. Values below are Galaxy's real ArpClip0 data."""
    spec = PresetSpec(
        name="X",
        description="",
        arp=ArpSpec(
            shape="random_drift",
            rate=0.4615384638309479,
            gate=18.421052396297455,
            dotted=True,
            transpose_shift=12.0,
            transpose_shape="down",
            chance=89.91228342056274,
            offset=1.0,
            transpose_range=2.0,
            retrig_rate=11.0,
            first_note_retrig=True,
            note_retrig=True,
            velo_enabled=True,
            wrap_range=14.0,
        ),
    )
    data = apply_spec(init_data, spec)
    clip = data["ArpClip0"]["plainParams"]
    assert clip["kParamChance"] == 89.91228342056274
    assert clip["kParamOffset"] == 1.0
    assert clip["kParamTransposeRange"] == 2.0
    assert clip["kParamRetrigRate"] == 11.0
    assert clip["kParamFirstNoteRetrig"] == 1.0
    assert clip["kParamNoteRetrig"] == 1.0
    assert clip["kParamVeloEnabled"] == 1.0
    assert clip["kParamWrapRange"] == 14.0

    extracted = extract_spec(data)
    assert extracted.arp.chance == 89.91228342056274
    assert extracted.arp.offset == 1.0
    assert extracted.arp.transpose_range == 2.0
    assert extracted.arp.retrig_rate == 11.0
    assert extracted.arp.first_note_retrig is True
    assert extracted.arp.note_retrig is True
    assert extracted.arp.velo_enabled is True
    assert extracted.arp.wrap_range == 14.0


def test_arp_second_playback_batch_2026_08_05_round_trip(init_data):
    """11 more Arp0/ArpClip fields found 2026-08-05 in a full audit of every
    real Arp0/ArpClip key across the corpus (prompted by 'are ALL the ARP
    controls reverse-engineered?'). 3 of them (range_wrap_mode/
    playback_mode/step_action) are deliberately unvalidated raw strings --
    see the schema.py comment above kParamRangeWrapMode."""
    spec = PresetSpec(
        name="X",
        description="",
        arp=ArpSpec(
            shape="up_down",
            key_zone_min=36.0,
            key_zone_max=126.0,
            midi_select_octave=-1.0,
            beat_retrig=True,
            launch_retrig=False,
            velo_retrig=True,
            velo_decay=3.9266837068857408,
            repeats=4.0,
            transpose_step=2.0,
            thru=True,
            range_wrap_mode="Phantom",
            playback_mode="Pendulum",
            playback_mode_time=2.0,
            step_action="Chord",
        ),
    )
    data = apply_spec(init_data, spec)
    arp0 = data["Arp0"]["plainParams"]
    clip = data["ArpClip0"]["plainParams"]
    assert arp0["kParamKeyZoneMin"] == 36.0
    assert arp0["kParamKeyZoneMax"] == 126.0
    assert arp0["kParamMidiSelectOctave"] == -1.0
    assert clip["kParamBeatRetrig"] == 1.0
    assert clip["kParamLaunchRetrig"] == 0.0
    assert clip["kParamVeloRetrig"] == 1.0
    assert clip["kParamVeloDecay"] == 3.9266837068857408
    assert clip["kParamRepeats"] == 4.0
    assert clip["kParamTranspose"] == 2.0
    assert clip["kParamThru"] == 1.0
    assert clip["kParamRangeWrapMode"] == "Phantom"
    assert clip["kParamPlaybackMode"] == "Pendulum"
    assert clip["kParamPlaybackModeTime"] == 2.0
    assert clip["kParamStepAction"] == "Chord"

    extracted = extract_spec(data)
    assert extracted.arp.key_zone_min == 36.0
    assert extracted.arp.key_zone_max == 126.0
    assert extracted.arp.midi_select_octave == -1.0
    assert extracted.arp.beat_retrig is True
    assert extracted.arp.launch_retrig is False
    assert extracted.arp.velo_retrig is True
    assert extracted.arp.velo_decay == 3.9266837068857408
    assert extracted.arp.repeats == 4.0
    assert extracted.arp.transpose_step == 2.0
    assert extracted.arp.thru is True
    assert extracted.arp.range_wrap_mode == "Phantom"
    assert extracted.arp.playback_mode == "Pendulum"
    assert extracted.arp.playback_mode_time == 2.0
    assert extracted.arp.step_action == "Chord"


def test_arp_playback_fields_unset_omitted(init_data):
    """Unset (the default) must NOT write any of the 8 new fields -- they're
    all minority-present in real content (6-31%), matching this project's
    'omission means real Serum default' convention used everywhere else."""
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="up_down"))
    data = apply_spec(init_data, spec)
    arp0 = data["Arp0"]["plainParams"]
    clip = data["ArpClip0"]["plainParams"]
    for key in ("kParamKeyZoneMin", "kParamKeyZoneMax", "kParamMidiSelectOctave"):
        assert key not in arp0, key
    for key in (
        "kParamChance",
        "kParamOffset",
        "kParamTransposeRange",
        "kParamRetrigRate",
        "kParamFirstNoteRetrig",
        "kParamNoteRetrig",
        "kParamVeloEnabled",
        "kParamVeloTarget",
        "kParamWrapRange",
        "kParamWrapPhantomNote",
        "kParamBeatRetrig",
        "kParamLaunchRetrig",
        "kParamVeloRetrig",
        "kParamVeloDecay",
        "kParamRepeats",
        "kParamTranspose",
        "kParamThru",
        "kParamRangeWrapMode",
        "kParamPlaybackMode",
        "kParamPlaybackModeTime",
        "kParamStepAction",
    ):
        assert key not in clip, key


def test_arp_unset_leaves_existing_arp_untouched(init_data):
    """Same 'None means don't touch' contract as `global` -- an edit that
    doesn't mention arp at all must not silently disable/reset an arp the
    preset already had."""
    data = copy.deepcopy(init_data)
    data["Arp0"] = {"plainParams": {"kParamEnabled": 1.0}}
    data["ArpClip0"] = {"clip": {}, "plainParams": {"kParamShape": "Played", "kParamRate": 0.5}}

    spec = PresetSpec(name="X", description="", filters=[FilterSpec(enabled=True)])
    new_data = apply_spec(data, spec)

    assert new_data["Arp0"]["plainParams"]["kParamEnabled"] == 1.0
    assert new_data["ArpClip0"]["plainParams"]["kParamShape"] == "Played"


def test_arp_can_be_explicitly_disabled(init_data):
    data = copy.deepcopy(init_data)
    data["Arp0"] = {"plainParams": {"kParamEnabled": 1.0}}

    spec = PresetSpec(name="X", description="", arp=ArpSpec(enabled=False))
    new_data = apply_spec(data, spec)

    assert new_data["Arp0"]["plainParams"]["kParamEnabled"] == 0.0


def test_arp_pattern_shape_rejected_with_clear_error(init_data):
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="pattern"))
    with pytest.raises(ValueError, match="needs arp.pattern set"):
        apply_spec(init_data, spec)


def test_arp_raw_pattern_shape_also_rejected(init_data):
    """The raw capitalized 'Pattern' (as it'd appear round-tripped from a
    real preset via extract_spec) must be caught too, not just the
    friendly lowercase 'pattern' name."""
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="Pattern"))
    with pytest.raises(ValueError, match="needs arp.pattern set"):
        apply_spec(init_data, spec)


def test_arp_unknown_shape_rejected(init_data):
    """A shape that's neither a curated friendly name nor a raw value in
    the confirmed real enum is caught by validate_params's enum check."""
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="not_a_real_shape"))
    with pytest.raises(ValueError, match="is not one of"):
        apply_spec(init_data, spec)


def test_arp_uncurated_raw_shape_passes_through(init_data):
    """Found live stress-testing against real content: the confirmed real
    shape enum is larger than the curated SIMPLE_ARP_SHAPES set (e.g.
    'UpDown', the 2nd most common value across 844 real presets after
    Pattern) -- a round-tripped edit that includes an oscillator's raw,
    uncurated-but-valid shape must not fail the way a genuinely unknown
    string does."""
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="UpDown"))
    data = apply_spec(init_data, spec)
    assert data["ArpClip0"]["plainParams"]["kParamShape"] == "UpDown"


def test_arp_passes_wire_type_scan(init_data):
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="random_drift", dotted=True))
    data = apply_spec(init_data, spec)
    assert scan_wire_types(data) == []


def test_arp_pattern_writes_real_note_list(init_data):
    notes = [
        ArpPatternNoteSpec(step=0, note_offset=0),
        ArpPatternNoteSpec(step=1, note_offset=3),
        ArpPatternNoteSpec(step=2, note_offset=7),
        ArpPatternNoteSpec(step=3, note_offset=0, length_steps=2.0),
    ]
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="pattern", pattern=notes))
    data = apply_spec(init_data, spec)

    assert data["ArpClip0"]["plainParams"]["kParamShape"] == "Pattern"
    clip_notes = data["ArpClip0"]["clip"]["notes"]
    assert len(clip_notes) == 4
    by_offset = {n["noteNum"]: n for n in clip_notes}
    assert by_offset[0]["timeStamp"] in (0.0, 0.75)  # two note_offset=0 notes, steps 0 and 3
    assert by_offset[3]["timeStamp"] == pytest.approx(0.25)
    assert by_offset[3]["length"] == pytest.approx(0.25)
    assert by_offset[7]["length"] == pytest.approx(0.25)
    # A pattern that fits in one bar still omits regionEndBeats -- a real
    # confirmed-working Factory preset's ArpClip0 (ARP - Acid101) omits it.
    assert "regionEndBeats" not in data["ArpClip0"]["clip"]
    assert scan_wire_types(data) == []


def _pattern_arp(*offsets: int, **kwargs) -> ArpSpec:
    return ArpSpec(
        shape="pattern",
        pattern=[ArpPatternNoteSpec(step=i, note_offset=o) for i, o in enumerate(offsets)],
        **kwargs,
    )


@pytest.mark.parametrize(
    ("offsets", "expected"),
    [
        ((0, 3, 7, 10), 12.0),  # within the octave: unchanged from the old fixed default
        ((0, 7, 12), 12.0),  # +12 itself plays exactly at W=12 (measured)
        ((0, 7, 12, 15), 15.0),  # the With That riff: W=12 played +15 as +2
        ((0, -5, -13), 13.0),  # negative offsets fold the same way (-13 played +0 at W=12)
        ((0, 12, 23), 23.0),  # +23 is the highest playable step (measured)
        ((0, -24, 12), 24.0),  # -24 plays exactly at W=24 (measured)
    ],
)
def test_arp_pattern_wrap_range_covers_widest_offset(init_data, offsets, expected):
    """Measured through real Serum 2026-12-13: with kParamWrapRange W a
    pattern note_offset in [-W, +W] plays exactly, anything outside folds
    back -- the old fixed 12.0 silently played wrong notes above +12."""
    spec = PresetSpec(name="X", description="", arp=_pattern_arp(*offsets))
    data = apply_spec(init_data, spec)
    assert data["ArpClip0"]["plainParams"]["kParamWrapRange"] == expected
    assert scan_wire_types(data) == []


def test_arp_pattern_explicit_wrap_range_is_kept(init_data):
    """An explicit wrap_range is a deliberate fold, never overridden -- and
    it's what a re-extracted preset carries through edit_preset."""
    spec = PresetSpec(name="X", description="", arp=_pattern_arp(0, 7, 15, wrap_range=12.0))
    data = apply_spec(init_data, spec)
    assert data["ArpClip0"]["plainParams"]["kParamWrapRange"] == 12.0
    assert extract_spec(data).arp.wrap_range == 12.0


@pytest.mark.parametrize("bad", [24, 30, -25])
def test_arp_pattern_offset_outside_playable_range_rejected(init_data, bad):
    """Measured: a +24 step plays +23 even at W=24 (clamped), and nothing
    beyond -24 can be reached -- the step would silently play another note,
    so fail loudly instead."""
    spec = PresetSpec(name="X", description="", arp=_pattern_arp(0, 12, bad))
    with pytest.raises(ValueError, match=re.escape(f"note_offset {bad:+d}")):
        apply_spec(init_data, spec)


def test_arp_non_pattern_shape_still_omits_wrap_range(init_data):
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="up_down"))
    data = apply_spec(init_data, spec)
    assert "kParamWrapRange" not in data["ArpClip0"]["plainParams"]


def test_arp_pattern_longer_than_a_bar_writes_its_loop_length(init_data):
    """Measured through real Serum 2026-12-13: without regionEndBeats a
    Pattern clip loops after one bar -- a 12-step pattern of 8ths restarted
    at step 8; with regionEndBeats=6.0 all 12 steps played."""
    spec = PresetSpec(
        name="X", description="", arp=_pattern_arp(*range(12), pattern_step_beats=0.5)
    )
    data = apply_spec(init_data, spec)
    assert data["ArpClip0"]["clip"]["regionEndBeats"] == 6.0
    assert scan_wire_types(data) == []


def test_arp_pattern_of_exactly_one_bar_still_omits_loop_length(init_data):
    """16 sixteenths = 4 beats = Serum's own loop: the verified-working path
    (every riff generated so far) must stay byte-for-byte unchanged."""
    spec = PresetSpec(name="X", description="", arp=_pattern_arp(*([0, 7] * 8)))
    data = apply_spec(init_data, spec)
    assert "regionEndBeats" not in data["ArpClip0"]["clip"]


def test_arp_pattern_explicit_loop_length_written(init_data):
    """Trailing rests / a loop shorter than the notes need an explicit value
    -- real Factory Pattern clips use 2.0, 4.5 and 16.0."""
    spec = PresetSpec(name="X", description="", arp=_pattern_arp(0, 3, 7, pattern_length_beats=8.0))
    data = apply_spec(init_data, spec)
    assert data["ArpClip0"]["clip"]["regionEndBeats"] == 8.0
    assert extract_spec(data).arp.pattern_length_beats == 8.0


def test_arp_pattern_real_loop_length_survives_an_edit(init_data):
    """A real preset's regionEndBeats used to be dropped on any edit (the
    clip is rebuilt from the spec) -- it must round-trip now."""
    data = copy.deepcopy(init_data)
    data["Arp0"] = {"plainParams": {"kParamEnabled": True}}
    data["ArpClip0"] = {
        "plainParams": {"kParamShape": "Pattern", "kParamRate": 0.5},
        "clip": {
            "notes": [
                {"noteNum": 0, "timeStamp": 0.0, "length": 0.25},
                {"noteNum": 7, "timeStamp": 0.5, "length": 0.25},
            ],
            "regionEndBeats": 2.0,
        },
    }
    extracted = extract_spec(data)
    assert extracted.arp.pattern_length_beats == 2.0
    extracted.global_.master_volume = 0.6
    new_data = apply_spec(data, extracted)
    assert new_data["ArpClip0"]["clip"]["regionEndBeats"] == 2.0


def test_arp_pattern_requires_pattern_notes(init_data):
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="pattern", pattern=[]))
    with pytest.raises(ValueError, match="needs arp.pattern set"):
        apply_spec(init_data, spec)


def test_arp_pattern_without_shape_pattern_rejected(init_data):
    """arp.pattern is set but shape wasn't explicitly changed to 'pattern' --
    a likely caller mistake, not something to silently override."""
    spec = PresetSpec(
        name="X",
        description="",
        arp=ArpSpec(shape="played", pattern=[ArpPatternNoteSpec(step=0, note_offset=0)]),
    )
    with pytest.raises(ValueError, match="shape is not 'pattern'"):
        apply_spec(init_data, spec)


def test_arp_pattern_round_trips_through_introspection(init_data):
    notes = [
        ArpPatternNoteSpec(step=0, note_offset=0),
        ArpPatternNoteSpec(step=2, note_offset=5, length_steps=2.0),
    ]
    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="pattern", pattern=notes))
    data = apply_spec(init_data, spec)

    extracted = extract_spec(data)
    assert extracted.arp.shape == "Pattern"
    assert extracted.arp.pattern_step_beats == pytest.approx(0.25)
    assert len(extracted.arp.pattern) == 2
    by_offset = {n.note_offset: n for n in extracted.arp.pattern}
    assert by_offset[0].step == 0
    assert by_offset[5].step == 2
    assert by_offset[5].length_steps == pytest.approx(2.0)

    # A full extract-then-reapply must not fail or alter the note data --
    # the natural edit_preset workflow of tweaking one unrelated field.
    extracted.global_.master_volume = 0.6
    new_data = apply_spec(data, extracted)
    assert new_data["ArpClip0"]["clip"]["notes"] == data["ArpClip0"]["clip"]["notes"]


def test_arp_switching_away_from_pattern_clears_stale_notes(init_data):
    data = copy.deepcopy(init_data)
    data["ArpClip0"] = {
        "clip": {"notes": [{"noteNum": 0, "timeStamp": 0.0, "length": 0.25, "channel": 0}]},
        "plainParams": {"kParamShape": "Pattern"},
    }

    spec = PresetSpec(name="X", description="", arp=ArpSpec(shape="played"))
    new_data = apply_spec(data, spec)

    assert new_data["ArpClip0"]["clip"] == {}
    assert new_data["ArpClip0"]["plainParams"]["kParamShape"] == "Played"


def test_lfo_extras_and_poly_count(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[LfoSpec(rate=5.0, mode="Free", beat_sync=True, delay=0.5, rise=0.3, smooth=20.0)],
        **{"global": GlobalSpec(poly_count=4.0)},
    )
    data = apply_spec(init_data, spec)

    lfo_params = data["LFO0"]["plainParams"]
    assert lfo_params["kParamBeatSync"] == 1.0
    assert type(lfo_params["kParamBeatSync"]) is float
    assert lfo_params["kParamDelay"] == 0.5
    assert lfo_params["kParamRise"] == 0.3
    assert lfo_params["kParamSmooth"] == 20.0
    assert data["Global0"]["plainParams"]["kParamPolyCount"] == 4.0

    extracted = extract_spec(data)
    assert extracted.lfos[0].beat_sync is True
    assert extracted.lfos[0].delay == 0.5
    assert extracted.global_.poly_count == 4.0


def test_lfo_shape_round_trips(init_data):
    """kParamType -- named algorithmic LFO shapes (random_sh/rossler/lorenz/
    path), found live 2026-07-29 diagnosing why a recreated preset sounded
    nothing like the real one (its busiest LFO was Sample & Hold, not a
    plain curve). Unset (None) must stay absent from plainParams -- it's a
    real, common state (plain/curve-drawn LFO), not a value to default."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[
            LfoSpec(rate=100.0, shape="random_sh"),
            LfoSpec(rate=10.0, shape="rossler"),
            LfoSpec(rate=5.0),  # unset -- must not write kParamType at all
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["LFO0"]["plainParams"]["kParamType"] == "RandomSH"
    assert data["LFO1"]["plainParams"]["kParamType"] == "Rossler"
    assert "kParamType" not in data["LFO2"]["plainParams"]

    extracted = extract_spec(data)
    assert extracted.lfos[0].shape == "random_sh"
    assert extracted.lfos[1].shape == "rossler"
    assert extracted.lfos[2].shape is None


def test_lfo_mono_and_swing_round_trip(init_data):
    """kParamMono -- found live 2026-07-29 diagnosing the same recreated
    preset: a real fast LFO stayed visibly moving even with no note held
    (kParamMono=1.0), while the recreation's LFO appeared frozen -- a
    per-voice (non-mono) LFO restarts its phase at every note-on, so under
    a fast arpeggiator it barely completes any cycle before being reset."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[LfoSpec(rate=100.0, mono=True, swing=1.0)],
    )
    data = apply_spec(init_data, spec)

    lfo0 = data["LFO0"]["plainParams"]
    assert lfo0["kParamMono"] == 1.0
    assert type(lfo0["kParamMono"]) is float
    assert lfo0["kParamSwing"] == 1.0

    extracted = extract_spec(data)
    assert extracted.lfos[0].mono is True
    assert extracted.lfos[0].swing == 1.0


def test_lfo_dotted_triplets_rate10x_round_trip(init_data):
    """kParamDotted/kParamTriplets/kParamRate10x -- found live 2026-07-29
    diffing every module's raw plainParams against a real preset. dotted/
    triplets mirror the arpeggiator's identically-named fields; rate10x is
    LFO-specific, presumed a x10 multiplier."""
    spec = PresetSpec(
        name="X",
        description="",
        lfos=[LfoSpec(rate=0.1, shape="rossler", dotted=True, triplets=True, rate10x=True)],
    )
    data = apply_spec(init_data, spec)

    lfo0 = data["LFO0"]["plainParams"]
    assert lfo0["kParamDotted"] == 1.0
    assert lfo0["kParamTriplets"] == 1.0
    assert lfo0["kParamRate10x"] == 1.0

    extracted = extract_spec(data)
    assert extracted.lfos[0].dotted is True
    assert extracted.lfos[0].triplets is True
    assert extracted.lfos[0].rate10x is True


def test_fxeq_can_be_generated(init_data):
    """Regression test: FXEQ has no kParamWet, but _build_fx_entry used to
    force one into every FX type's plainParams unconditionally, so FXEQ
    could never be generated at all (always failed validation)."""
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXEQ", params={"kParamGain1": 3.0})],
    )
    data = apply_spec(init_data, spec)
    fx_params = data["FXRack0"]["FX"][0]["FXEQ"]["plainParams"]
    assert "kParamWet" not in fx_params
    assert fx_params["kParamGain1"] == 3.0

    extracted = extract_spec(data)
    assert extracted.fx_chain[0].type == "FXEQ"
    assert extracted.fx_chain[0].params["kParamGain1"] == 3.0


def test_fx_flex_opaque_round_trip(init_data):
    """FxUnitSpec.flex -- an FX unit's own point-based curve data (e.g.
    FXDistortion's kXShaper mode), found 2026-08-01 recreating a real
    preset (Galaxy). Same {numPoints, xVals, yVals, curveVals} structure
    as LfoSpec.curve's storage, but treated as fully opaque here (no
    interpretation/validation) since the semantics aren't independently
    confirmed for FX units the way they are for the LFO curve widget."""
    real_flex = [
        {
            "curveVals": [0.7355513996138997, 0.5],
            "numPoints": 1,
            "xVals": [0.0, 1.0],
            "yVals": [1.0, 0.0],
        },
        {
            "curveVals": [0.5, 0.5, 0.5],
            "numPoints": 2,
            "xVals": [0.0, 0.15886896306818182, 1.0],
            "yVals": [1.0, 0.6481811052123552, 0.0],
        },
    ]
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXDistortion", wet=100.0, flex=real_flex)],
    )
    data = apply_spec(init_data, spec)

    assert data["FXRack0"]["FX"][0]["flex"] == real_flex

    extracted = extract_spec(data)
    assert extracted.fx_chain[0].flex == real_flex


def test_voice_unison_untouched_when_unset(init_data):
    spec = PresetSpec(name="X", description="")
    data = apply_spec(init_data, spec)

    assert data.get("VoicePanel0") == init_data.get("VoicePanel0")
    assert extract_spec(data).voice_unison is None


def test_voice_unison_ground_truth_round_trip(init_data):
    """VoiceUnisonSpec -- decoded 2026-08-05 via 2 live ground-truth tests
    (same technique as LFO curveVals): (1) the user typed '-20' into voice
    6's PAN bar in a real Serum instance and saved; the raw
    kParamVoice6Pan Serum wrote back was -20.259740948677063 (an exact
    multiple of Serum's internal 10/77 quantization step, confirming raw
    value ~= displayed percentage). (2) the user typed 50/200 into the
    GLOBAL tab's SCALING row (ENVS/LFOS) and saved; raw values read back
    were 50.00000178235441/200.00002031953676, confirming a clean 1:1
    percent mapping for those too. Values below are Galaxy's real
    VoicePanel0 data (post-edit for voice 6's pan)."""
    spec = PresetSpec(
        name="X",
        description="",
        voice_unison=VoiceUnisonSpec(
            pan=[
                -1.2987017631530762,
                3.8961052894592285,
                -7.14285671710968,
                5.194807052612305,
                -10.38961112499237,
                -20.259740948677063,
                37.662339210510254,
                -29.870130121707916,
            ],
            detune=[1.2987017631530762],
            filter_cutoff=[75.32467842102051],
            env_time=[2.5974035263061523],
            mod1=[-100.0],
            mod2=[11.688315868377686],
            random_pan=18.000000715255737,
            random_detune=12.0,
            random_detune_10x=True,
            random_env_time=9.0,
            random_filter_cutoff=9.0,
            scaling_env_time=162.18102398133,
            scaling_lfo_time=1000.0,
            scaling_lfo_time_snap=True,
            affects_osc_a=True,
            affects_osc_b=False,
            affects_osc_c=False,
            affects_osc_noise=False,
            affects_osc_sub=True,
            voice_count=8.0,
        ),
    )
    data = apply_spec(init_data, spec)
    vp = data["VoicePanel0"]["plainParams"]
    assert vp["kParamVoice6Pan"] == -20.259740948677063
    assert vp["kParamVoice7Pan"] == 37.662339210510254
    assert vp["kParamVoice1Detune"] == 1.2987017631530762
    assert vp["kParamVoice1FilterCutoff"] == 75.32467842102051
    assert vp["kParamVoice1EnvTime"] == 2.5974035263061523
    assert vp["kParamVoice1Mod1"] == -100.0
    assert vp["kParamVoice1Mod2"] == 11.688315868377686
    assert vp["kParamGlobalRandomOscPan"] == 18.000000715255737
    assert vp["kParamGlobalRandomOscDetune"] == 12.0
    assert vp["kParamGlobalRandomOscDetune10x"] == 1.0
    assert vp["kParamGlobalRandomEnvTime"] == 9.0
    assert vp["kParamGlobalRandomFilterCutoff"] == 9.0
    assert vp["kParamGlobalScalingEnvTime"] == 162.18102398133
    assert vp["kParamGlobalScalingLfoTime"] == 1000.0
    assert vp["kParamGlobalScalingLfoTimeSnap"] == 1.0
    assert vp["kParamOscA"] == 1.0
    assert vp["kParamOscB"] == 0.0
    assert vp["kParamOscS"] == 1.0
    assert vp["kParamVoiceCount"] == 8.0

    extracted = extract_spec(data)
    vu = extracted.voice_unison
    assert vu.pan[5] == -20.259740948677063
    assert vu.pan[6] == 37.662339210510254
    assert len(vu.pan) == 8
    assert vu.detune == [1.2987017631530762]
    assert vu.filter_cutoff == [75.32467842102051]
    assert vu.env_time == [2.5974035263061523]
    assert vu.mod1 == [-100.0]
    assert vu.mod2 == [11.688315868377686]
    assert vu.random_pan == 18.000000715255737
    assert vu.random_detune == 12.0
    assert vu.random_detune_10x is True
    assert vu.random_env_time == 9.0
    assert vu.random_filter_cutoff == 9.0
    assert vu.scaling_env_time == 162.18102398133
    assert vu.scaling_lfo_time == 1000.0
    assert vu.scaling_lfo_time_snap is True
    assert vu.affects_osc_a is True
    assert vu.affects_osc_b is False
    assert vu.affects_osc_sub is True
    assert vu.voice_count == 8.0


def test_voice_unison_middle_gap_round_trips_as_none(init_data):
    """A genuinely absent middle voice (found live: kParamVoice2EnvTime
    absent while voices 1 and 3 had it set) must round-trip as `None`, not
    get silently coerced to 0.0 -- same 'presence forces the DSP stage'
    discipline as every other module in this codebase."""
    spec = PresetSpec(
        name="X",
        description="",
        voice_unison=VoiceUnisonSpec(env_time=[2.5974035263061523, None, -1.2987017631530762]),
    )
    data = apply_spec(init_data, spec)
    vp = data["VoicePanel0"]["plainParams"]
    assert vp["kParamVoice1EnvTime"] == 2.5974035263061523
    assert "kParamVoice2EnvTime" not in vp
    assert vp["kParamVoice3EnvTime"] == -1.2987017631530762

    extracted = extract_spec(data)
    assert extracted.voice_unison.env_time == [2.5974035263061523, None, -1.2987017631530762]


def test_fx_wet_and_lfo_macro_mod_destinations(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXReverb", wet=0.0), FxUnitSpec(type="FXDelay", wet=20.0)],
        mod_routes=[
            ModRouteSpec(source="macro0", destination="fx0.wet", amount=50.0),
            ModRouteSpec(source="lfo0", destination="lfo1.rate", amount=30.0),
            ModRouteSpec(source="macro1", destination="macro0.value", amount=10.0),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["destModuleTypeString"] == "FXReverb"
    assert data["ModSlot0"]["destModuleID"] == 0
    assert data["ModSlot0"]["destModuleParamName"] == "kParamWet"
    assert data["ModSlot0"]["destModuleParamID"] == 1

    assert data["ModSlot1"]["destModuleTypeString"] == "LFO"
    assert data["ModSlot1"]["destModuleID"] == 1
    assert data["ModSlot1"]["destModuleParamName"] == "kParamRate"

    assert data["ModSlot2"]["destModuleTypeString"] == "Macro"
    assert data["ModSlot2"]["destModuleID"] == 0

    extracted = extract_spec(data)
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["fx0.wet"] == "macro0"
    assert routes["lfo1.rate"] == "lfo0"
    assert routes["macro0.value"] == "macro1"


def test_fx_chain_across_multiple_racks(init_data):
    """Serum can run up to 3 FX racks in PARALLEL -- found live 2026-07-29
    in a real Unmute preset with a second, independent chain (incl. a
    reverb and a bode shifter) this project had never read or written
    before. destModuleID for an FX unit is rack*100 + position-within-rack
    (confirmed against that real preset's raw ModSlot data)."""
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[
            FxUnitSpec(type="FXComp", wet=100.0),  # rack 0, position 0
            FxUnitSpec(type="FXEQ", wet=100.0),  # rack 0, position 1
            FxUnitSpec(type="FXReverb", wet=25.0, rack=1),  # rack 1, position 0
            FxUnitSpec(type="FXDelay", wet=30.0, rack=1),  # rack 1, position 1
        ],
        mod_routes=[
            ModRouteSpec(source="macro0", destination="fx0.wet", amount=10.0),  # FXComp, rack0
            ModRouteSpec(source="macro1", destination="fx2.wet", amount=20.0),  # FXReverb, rack1
            ModRouteSpec(source="macro2", destination="fx3.wet", amount=30.0),  # FXDelay, rack1
        ],
    )
    data = apply_spec(init_data, spec)

    assert [fx["type"] for fx in data["FXRack0"]["FX"]] == [5, 7]  # FXComp, FXEQ
    assert [fx["type"] for fx in data["FXRack1"]["FX"]] == [6, 4]  # FXReverb, FXDelay

    # fx0 (FXComp, rack0 pos0) -> destModuleID 0; fx2 (FXReverb, rack1 pos0)
    # -> destModuleID 100; fx3 (FXDelay, rack1 pos1) -> destModuleID 101.
    dest_by_source = {
        tuple(v["source"]): (v["destModuleTypeString"], v["destModuleID"])
        for k, v in data.items()
        if isinstance(k, str) and k.startswith("ModSlot") and v.get("source")
    }
    assert dest_by_source[(25, 0)] == ("FXComp", 0)  # macro0
    assert dest_by_source[(26, 0)] == ("FXReverb", 100)  # macro1
    assert dest_by_source[(27, 0)] == ("FXDelay", 101)  # macro2

    extracted = extract_spec(data)
    assert [(fx.type, fx.rack) for fx in extracted.fx_chain] == [
        ("FXComp", 0),
        ("FXEQ", 0),
        ("FXReverb", 1),
        ("FXDelay", 1),
    ]
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["fx0.wet"] == "macro0"
    assert routes["fx2.wet"] == "macro1"
    assert routes["fx3.wet"] == "macro2"


def test_global_voice_amp_and_fx_balance_mod_destinations(init_data):
    """Global.kParamVoiceAmp and FXUtils.kParamBalance -- found live
    2026-07-29 recreating two different real Unmute presets (both used
    key_track -> Global.kParamVoiceAmp; one also used lfo -> FXUtils.
    kParamBalance), the last 2 of Dreams's 14 real mod routes this project
    couldn't reproduce until now (14/14 after this fix)."""
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXUtils", wet=100.0)],
        mod_routes=[
            ModRouteSpec(source="key_track", destination="global.voice_amp", amount=-51.9),
            ModRouteSpec(source="lfo2", destination="fx0.balance", amount=39.7),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["destModuleTypeString"] == "Global"
    assert data["ModSlot0"]["destModuleID"] == 0
    assert data["ModSlot0"]["destModuleParamName"] == "kParamVoiceAmp"
    assert data["ModSlot0"]["destModuleParamID"] == 2

    assert data["ModSlot1"]["destModuleTypeString"] == "FXUtils"
    assert data["ModSlot1"]["destModuleParamName"] == "kParamBalance"
    assert data["ModSlot1"]["destModuleParamID"] == 4

    extracted = extract_spec(data)
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["global.voice_amp"] == "key_track"
    assert routes["fx0.balance"] == "lfo2"


def test_fxutils_level_out_mod_destination(init_data):
    """FXUtils.kParamLevelOut -- found live 2026-07-29 recreating
    UN_PLACES_BA_Beyond in one shot: its real ModSlot0/2 both route into
    this (lfo0 and macro0 respectively), previously unmapped and silently
    dropped -- the missing lfo0 route was also why that LFO looked inert
    (not actually driving anything) in the recreation."""
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXUtils", wet=100.0)],
        mod_routes=[
            ModRouteSpec(source="lfo0", destination="fx0.level_out", amount=-100.0),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["destModuleTypeString"] == "FXUtils"
    assert data["ModSlot0"]["destModuleParamName"] == "kParamLevelOut"
    assert data["ModSlot0"]["destModuleParamID"] == 2

    extracted = extract_spec(data)
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["fx0.level_out"] == "lfo0"


def test_fxdelay_beat_sync_false_writes_explicitly_for_real_seconds(init_data):
    """FXDelay.kParamBeatSync -- a real, never-before-catalogued param found
    2026-08-01 via VST3 binary string mining, same bug class as
    LfoSpec.beat_sync: kParamTimeL/kParamTimeR's 'unit=seconds' label only
    holds when kParamBeatSync is explicitly False; every serum-mcp-
    generated FXDelay before this fix silently omitted it and fell back to
    Serum's real BPM-synced default instead. Confirmed live via onset-
    detection echo-timing measurement -- see docs/PARAMETER_SCHEMA.md item
    6d. No mapping.py change needed (FxUnitSpec.params already allows
    unrecognized keys through), only the schema.py FX_PARAMS addition this
    test locks in."""
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[
            FxUnitSpec(
                type="FXDelay",
                wet=100.0,
                params={"kParamTimeL": 0.1, "kParamTimeR": 0.1, "kParamBeatSync": False},
            )
        ],
    )
    data = apply_spec(init_data, spec)

    fp = data["FXRack0"]["FX"][0]["FXDelay"]["plainParams"]
    assert fp["kParamTimeL"] == 0.1
    assert fp["kParamTimeR"] == 0.1
    assert fp["kParamBeatSync"] == 0.0  # bool-kind normalized to CBOR-safe float


def test_oscillator_warp_amount2_mod_destination(init_data):
    """WTOsc.kParamWarp2 (destModuleParamID 3) -- the second warp lane's own
    amount as a mod destination, distinct from warp_amount (ID 0) and
    warp_var2 (ID 4). Found live 2026-07-29 recreating UN_PLACES_BA_Beyond:
    its real ModSlot5 (macro4 -> WTOsc2.kParamWarp2) was previously unmapped
    and silently dropped -- the missing 9th of 9 real active mod routes."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(warp_mode2="filter_lpf", warp_amount2=0.5)],
        mod_routes=[
            ModRouteSpec(source="macro4", destination="oscillator0.warp_amount2", amount=28.05),
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["ModSlot0"]["destModuleTypeString"] == "WTOsc"
    assert data["ModSlot0"]["destModuleParamName"] == "kParamWarp2"
    assert data["ModSlot0"]["destModuleParamID"] == 3

    extracted = extract_spec(data)
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["oscillator0.warp_amount2"] == "macro4"


def test_new_mod_destinations_2026_07_30_survey_round_trip(init_data):
    """filter{i}.wet/var/stereo/level_out, oscillator3.noise_color, arp.gate/
    rate, global.voice_scaling_env_time/lfo_time -- confirmed via a
    626-preset corpus survey of every real ModSlot's destModuleParamID,
    closing out item 1b's remaining destination gaps in
    docs/PARAMETER_SCHEMA.md §5 (VoiceFilter.kParamWet, NoiseOsc.kParamColor,
    Arp params, VoicePanel.kParamGlobalScalingEnvTime/LfoTime)."""
    spec = PresetSpec(
        name="X",
        description="",
        filters=[FilterSpec(), FilterSpec()],
        mod_routes=[
            ModRouteSpec(source="lfo0", destination="filter0.wet", amount=10.0),
            ModRouteSpec(source="lfo1", destination="filter1.var", amount=11.0),
            ModRouteSpec(source="lfo2", destination="filter0.stereo", amount=12.0),
            ModRouteSpec(source="lfo3", destination="filter1.level_out", amount=13.0),
            ModRouteSpec(source="macro0", destination="oscillator3.noise_color", amount=14.0),
            ModRouteSpec(source="macro1", destination="arp.gate", amount=15.0),
            ModRouteSpec(source="macro2", destination="arp.rate", amount=16.0),
            ModRouteSpec(source="macro3", destination="global.voice_scaling_env_time", amount=17.0),
            ModRouteSpec(source="macro4", destination="global.voice_scaling_lfo_time", amount=18.0),
        ],
    )
    data = apply_spec(init_data, spec)

    expected = {
        "ModSlot0": ("VoiceFilter", "kParamWet", 1),
        "ModSlot1": ("VoiceFilter", "kParamVar", 6),
        "ModSlot2": ("VoiceFilter", "kParamStereo", 7),
        "ModSlot3": ("VoiceFilter", "kParamLevelOut", 8),
        "ModSlot4": ("NoiseOsc", "kParamColor", 0),
        "ModSlot5": ("Arp", "kParamGate", 6),
        "ModSlot6": ("Arp", "kParamRate", 1),
        "ModSlot7": ("VoicePanel", "kParamGlobalScalingEnvTime", 58),
        "ModSlot8": ("VoicePanel", "kParamGlobalScalingLfoTime", 59),
    }
    for slot, (dest_type, param_name, param_id) in expected.items():
        assert data[slot]["destModuleTypeString"] == dest_type
        assert data[slot]["destModuleParamName"] == param_name
        assert data[slot]["destModuleParamID"] == param_id

    extracted = extract_spec(data)
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["filter0.wet"] == "lfo0"
    assert routes["filter1.var"] == "lfo1"
    assert routes["filter0.stereo"] == "lfo2"
    assert routes["filter1.level_out"] == "lfo3"
    assert routes["oscillator3.noise_color"] == "macro0"
    assert routes["arp.gate"] == "macro1"
    assert routes["arp.rate"] == "macro2"
    assert routes["global.voice_scaling_env_time"] == "macro3"
    assert routes["global.voice_scaling_lfo_time"] == "macro4"


def test_new_mod_destinations_2026_08_01_survey_round_trip(init_data):
    """oscillator3.noise_initial_phase/noise_fine, arp.chance/offset/
    transpose_range, fx{i}.width/hpf/lpf/lf_xover (FXUtils), fx{i}.freq2
    (FXEQ) -- confirmed via an 876-preset corpus survey (Factory + every
    third-party bank on this machine, not just the original 626), closing
    the rest of item 1b's/Galaxy's remaining destination gaps."""
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[
            FxUnitSpec(type="FXUtils", wet=100.0),
            FxUnitSpec(type="FXEQ", wet=100.0),
        ],
        mod_routes=[
            ModRouteSpec(
                source="macro0", destination="oscillator3.noise_initial_phase", amount=10.0
            ),
            ModRouteSpec(source="macro1", destination="oscillator3.noise_fine", amount=11.0),
            ModRouteSpec(source="macro2", destination="arp.chance", amount=12.0),
            ModRouteSpec(source="macro3", destination="arp.offset", amount=13.0),
            ModRouteSpec(source="macro4", destination="arp.transpose_range", amount=14.0),
            ModRouteSpec(source="lfo0", destination="fx0.width", amount=15.0),
            ModRouteSpec(source="lfo1", destination="fx0.hpf", amount=16.0),
            ModRouteSpec(source="lfo2", destination="fx0.lpf", amount=17.0),
            ModRouteSpec(source="lfo3", destination="fx0.lf_xover", amount=18.0),
            ModRouteSpec(source="lfo4", destination="fx1.freq2", amount=19.0),
        ],
    )
    data = apply_spec(init_data, spec)

    expected = {
        "ModSlot0": ("NoiseOsc", "kParamInitialPhase", 2),
        "ModSlot1": ("NoiseOsc", "kParamFine", 1),
        "ModSlot2": ("Arp", "kParamChance", 7),
        "ModSlot3": ("Arp", "kParamOffset", 4),
        "ModSlot4": ("Arp", "kParamTransposeRange", 3),
        "ModSlot5": ("FXUtils", "kParamWidth", 3),
        "ModSlot6": ("FXUtils", "kParamHPF", 7),
        "ModSlot7": ("FXUtils", "kParamLPF", 8),
        "ModSlot8": ("FXUtils", "kParamLFXover", 6),
        "ModSlot9": ("FXEQ", "kParamFreq2", 2),
    }
    for slot, (dest_type, param_name, param_id) in expected.items():
        assert data[slot]["destModuleTypeString"] == dest_type
        assert data[slot]["destModuleParamName"] == param_name
        assert data[slot]["destModuleParamID"] == param_id

    extracted = extract_spec(data)
    routes = {r.destination: r.source for r in extracted.mod_routes}
    assert routes["oscillator3.noise_initial_phase"] == "macro0"
    assert routes["oscillator3.noise_fine"] == "macro1"
    assert routes["arp.chance"] == "macro2"
    assert routes["arp.offset"] == "macro3"
    assert routes["arp.transpose_range"] == "macro4"
    assert routes["fx0.width"] == "lfo0"
    assert routes["fx0.hpf"] == "lfo1"
    assert routes["fx0.lpf"] == "lfo2"
    assert routes["fx0.lf_xover"] == "lfo3"
    assert routes["fx1.freq2"] == "lfo4"


def test_fx_chain_edit_only_touches_racks_present(init_data):
    """A rack with zero entries in spec.fx_chain must be left untouched --
    most callers don't know rack 1/2 exist, so an edit that only mentions
    rack 0 must not silently wipe a real rack-1 chain that was already
    there."""
    init_data["FXRack1"] = {
        "FX": [{"type": 6, "kUIParamMixOrGain": 0.0, "FXReverb": {"plainParams": {}}}]
    }
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXComp", wet=100.0)],  # rack 0 only
    )
    data = apply_spec(init_data, spec)

    assert [fx["type"] for fx in data["FXRack0"]["FX"]] == [5]
    assert [fx["type"] for fx in data["FXRack1"]["FX"]] == [6]  # untouched


def test_fx_wet_mod_destination_errors(init_data):
    # References a slot that doesn't exist in fx_chain.
    spec = PresetSpec(
        name="X",
        description="",
        mod_routes=[ModRouteSpec(source="lfo0", destination="fx0.wet", amount=10.0)],
    )
    with pytest.raises(ValueError, match="fx_chain\\[0\\]"):
        apply_spec(init_data, spec)

    # FXEQ has no wet knob to modulate.
    spec = PresetSpec(
        name="X",
        description="",
        fx_chain=[FxUnitSpec(type="FXEQ")],
        mod_routes=[ModRouteSpec(source="lfo0", destination="fx0.wet", amount=10.0)],
    )
    with pytest.raises(ValueError, match="no kParamWet"):
        apply_spec(init_data, spec)


def test_omitting_global_does_not_reset_it(init_data):
    """Regression test (found via real-world use, not a unit test): unlike
    oscillators/filters/envelopes/etc. -- lists only touched per index when
    present -- `global` is a single nested object that always has a value,
    since PresetSpec() with no "global" key still gets a default-valued
    GlobalSpec(). apply_spec used to write it unconditionally, so an
    edit_preset call that didn't repeat the current global settings would
    silently reset master_volume/mono/portamento/poly_count to defaults --
    breaking the "only change what you specify" contract every other
    section honors. Caught when poly_count silently dropped from 6 to 8
    (the default) after an edit that only touched oscillators/filters."""
    first = PresetSpec(
        name="X", description="", **{"global": GlobalSpec(poly_count=6.0, mono=True)}
    )
    data = apply_spec(init_data, first)
    assert data["Global0"]["plainParams"]["kParamPolyCount"] == 6.0

    second = PresetSpec(name="X", description="", filters=[FilterSpec(enabled=True, cutoff=0.9)])
    data = apply_spec(data, second)
    assert data["Global0"]["plainParams"]["kParamPolyCount"] == 6.0
    assert data["Global0"]["plainParams"]["kParamMonoToggle"] == 1.0


def test_different_oscillators_can_use_different_wavetables(init_data):
    """Regression test: the init fixture assigns the same wavetable file to
    every WTOsc slot, and apply_spec never touched that file reference, so
    every generated preset used the identical table for every oscillator
    (found via real-world use -- a pad's two layers sounded thin because
    both were literally the same wavetable at different octaves)."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(enabled=True, wavetable="pwm", table_position=30.0),
            OscillatorSpec(enabled=True, wavetable="harmonic_smooth", table_position=100.0),
        ],
    )
    data = apply_spec(init_data, spec)

    wt0 = data["Oscillator0"]["WTOsc0"]
    assert wt0["relativePathToWT"] == "Analog/PWM Juno.wav"
    assert wt0["numFrames"] == 229376
    assert type(wt0["numFrames"]) is int  # not a float -- real Serum presets use int here
    wt1 = data["Oscillator1"]["WTOsc1"]
    assert wt1["relativePathToWT"] == "S2 Tables/Digital/Harmonic Series Smooth.wav"
    assert wt0["relativePathToWT"] != wt1["relativePathToWT"]

    extracted = extract_spec(data)
    assert extracted.oscillators[0].wavetable == "pwm"
    assert extracted.oscillators[1].wavetable == "harmonic_smooth"


def test_unknown_wavetable_rejected(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, wavetable="not_a_real_table")],
    )
    with pytest.raises(ValueError, match="unknown wavetable"):
        apply_spec(init_data, spec)


def _write_minimal_wav(path: Path, num_samples: int = 2048) -> None:
    """A minimal valid mono 16-bit PCM WAV, just enough for
    sample_library.read_wav_metadata to read a real header from."""
    import struct as _struct

    data = b"\x00\x00" * num_samples
    fmt_chunk = _struct.pack("<HHIIHH", 1, 1, 44100, 44100 * 2, 2, 16)
    body = bytearray()
    body += b"fmt " + _struct.pack("<I", len(fmt_chunk)) + fmt_chunk
    body += b"data" + _struct.pack("<I", len(data)) + data
    riff = bytearray(b"RIFF")
    riff += _struct.pack("<I", 4 + len(body))
    riff += b"WAVE"
    riff += body
    path.write_bytes(bytes(riff))


def test_noncurated_wavetable_falls_back_to_reading_the_real_file(init_data, tables_dir):
    """Found live editing real Factory/third-party presets: a non-curated
    table (e.g. a genuine Serum 2 factory table not in SIMPLE_WAVETABLES)
    used to always raise "unknown wavetable", even though the file is real
    -- 56% of a real 844-preset sample referenced at least one. Falls back
    to reading the actual file's header instead of assuming a typo."""
    nested = tables_dir / "Analog"
    nested.mkdir(parents=True, exist_ok=True)
    _write_minimal_wav(nested / "Custom Table.wav")

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, wavetable="Analog/Custom Table.wav")],
    )
    data = apply_spec(init_data, spec)
    assert data["Oscillator0"]["WTOsc0"]["relativePathToWT"] == "Analog/Custom Table.wav"
    assert data["Oscillator0"]["WTOsc0"]["numFrames"] == 2048


def test_noncurated_wavetable_leading_slash_path_resolves_correctly(init_data, tables_dir):
    """Found live in real Factory CBOR data: some tables are referenced with
    a LEADING slash (e.g. "/Analog/Basic Shapes.wav", confirmed in
    Factory/Bass/808/808 - Drill.SerumPreset -- genuine Serum data, not
    malformed). pathlib's `/` operator treats a leading-slash right operand
    as anchored to the drive root and silently discards the left side --
    `Path("C:/Tables") / "/Analog/x.wav"` resolves to "C:/Analog/x.wav", not
    "C:/Tables/Analog/x.wav" -- so a naive join always reported "file not
    found" for these."""
    nested = tables_dir / "Analog"
    nested.mkdir(parents=True, exist_ok=True)
    _write_minimal_wav(nested / "Basic Shapes.wav")

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, wavetable="/Analog/Basic Shapes.wav")],
    )
    data = apply_spec(init_data, spec)
    assert data["Oscillator0"]["WTOsc0"]["relativePathToWT"] == "/Analog/Basic Shapes.wav"
    assert data["Oscillator0"]["WTOsc0"]["numFrames"] == 2048


def test_custom_harmonics_synthesizes_and_writes_a_wavetable(init_data, tables_dir):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                custom_harmonics=[[1.0], [1.0, 0.5, 0.0, 0.25], [1.0, 0.7, 0.5, 0.35, 0.25, 0.2]],
            )
        ],
    )
    data = apply_spec(init_data, spec)

    wt0 = data["Oscillator0"]["WTOsc0"]
    assert wt0["numFrames"] == 3 * 2048
    assert wt0["sampleRate"] == 44100
    assert wt0["numChannels"] == 1
    assert wt0["relativePathToWT"].startswith("User/serum-mcp/wt_")
    assert wt0["relativePathToWT"].endswith(".wav")

    written_file = tables_dir / wt0["relativePathToWT"]
    assert written_file.exists()
    assert written_file.read_bytes()[:4] == b"RIFF"

    extracted = extract_spec(data)
    assert extracted.oscillators[0].wavetable == wt0["relativePathToWT"]


def test_custom_harmonics_deterministic_filename_reused(init_data, tables_dir):
    """Identical harmonic content should reuse the same file rather than
    writing a duplicate every time."""
    harmonics = [[1.0, 0.3]]
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, custom_harmonics=harmonics)],
    )
    data1 = apply_spec(init_data, spec)
    path1 = data1["Oscillator0"]["WTOsc0"]["relativePathToWT"]

    data2 = apply_spec(init_data, spec)
    path2 = data2["Oscillator0"]["WTOsc0"]["relativePathToWT"]

    assert path1 == path2
    assert len(list((tables_dir / "User" / "serum-mcp").iterdir())) == 1


def test_custom_harmonics_too_many_frames_rejected(init_data, tables_dir):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, custom_harmonics=[[1.0]] * 300)],
    )
    with pytest.raises(ValueError, match="max is 256"):
        apply_spec(init_data, spec)


def test_default_wt_oscillator_writes_kparamtype_wt(init_data, tables_dir):
    """Every WT-engine oscillator must explicitly declare kOsc_WT now (not
    just rely on it being the implicit default), so a later partial edit
    that switches this slot to SampleOsc and back can't leave a stale
    engine selector behind."""
    spec = PresetSpec(name="X", description="", oscillators=[OscillatorSpec(enabled=True)])
    data = apply_spec(init_data, spec)
    assert data["Oscillator0"]["plainParams"]["kParamType"] == "kOsc_WT"


def test_sample_playback_source_writes_sampleosc_and_engine_selector(
    init_data, tables_dir, samples_dir, tmp_path
):
    source = tmp_path / "kick.wav"
    _write_wav_fixture(source)

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                sample_playback_source=str(source),
                warp_amount=0.4,
                warp_mode="soft_clip",
            )
        ],
    )
    data = apply_spec(init_data, spec)

    osc0 = data["Oscillator0"]
    assert osc0["plainParams"]["kParamType"] == "kOsc_Sample"
    # No loop requested -- must not appear at all (absence == one-shot,
    # per the factory-preset survey; there's no observed "off" enum value).
    assert "kParamLoopMode" not in osc0["plainParams"]

    sample0 = osc0["SampleOsc0"]
    assert sample0["numChannels"] == 1
    assert sample0["sampleRate"] == 44100
    assert sample0["numFrames"] == 4410
    assert sample0["samplePathRelative"].startswith("User/serum-mcp/smp_")
    assert sample0["samplePathRelative"].endswith(".wav")
    assert sample0["plainParams"]["kParamWarp"] == 0.4
    assert sample0["plainParams"]["kParamWarpMenu"] == "kDistSoftClip"

    written_file = samples_dir / sample0["samplePathRelative"]
    assert written_file.exists()
    assert written_file.read_bytes() == source.read_bytes()

    # WTOsc0 must be left alone (still the base fixture's inert sentinel),
    # not populated alongside the now-inactive-engine data.
    assert osc0["WTOsc0"] == init_data["Oscillator0"]["WTOsc0"]


def test_granular_density_and_grain_length_curves_match_real_serum_calibration(
    init_data, tables_dir, samples_dir, tmp_path
):
    """Locks in the exact curves against the real (displayed, raw) pairs
    collected live 2026-07-30 by typing exact DENS/LENGTH-knob values into
    a real Serum 2 instance and reading back the saved file's raw CBOR
    value -- not just the formula's own self-consistency. kParamDensity:
    quartic (raw = displayed**4 / 810); kParamGrainLength: linear
    (raw = displayed / 1000). See docs/PARAMETER_SCHEMA.md item 3 for the
    full story (this fixed a real bug found live: the original
    grain-length code wrote the intended displayed number directly as the
    raw value, which is 1000x too large)."""
    source = tmp_path / "texture.wav"
    _write_wav_fixture(source)

    real_density_pairs = [
        (5.0, 0.7716049382716046),
        (15.0, 62.49999999999999),
        (25.0, 482.2530864197531),
    ]
    real_grain_length_pairs = [(0.05, 5.000000000000001e-05), (0.3, 0.0003), (1.0, 0.001)]

    for displayed_density, real_raw_density in real_density_pairs:
        spec = PresetSpec(
            name="X",
            description="",
            oscillators=[
                OscillatorSpec(
                    enabled=True, granular_source=str(source), granular_density=displayed_density
                )
            ],
        )
        data = apply_spec(init_data, spec)
        assert data["Oscillator0"]["GranularOsc0"]["plainParams"]["kParamDensity"] == pytest.approx(
            real_raw_density
        )

    for displayed_length, real_raw_length in real_grain_length_pairs:
        spec = PresetSpec(
            name="X",
            description="",
            oscillators=[
                OscillatorSpec(
                    enabled=True,
                    granular_source=str(source),
                    granular_grain_length=displayed_length,
                )
            ],
        )
        data = apply_spec(init_data, spec)
        assert data["Oscillator0"]["GranularOsc0"]["plainParams"][
            "kParamGrainLength"
        ] == pytest.approx(real_raw_length)


def test_granular_source_writes_granularosc_and_engine_selector(
    init_data, tables_dir, samples_dir, tmp_path
):
    """GranularOsc -- decoded 2026-07-30 via a 626-preset corpus survey and
    VST3 binary string mining (see docs/PARAMETER_SCHEMA.md item 3).
    Structurally identical to SampleOsc's own file-reference shape, so
    reuses the same copy-into-Samples-library mechanism."""
    source = tmp_path / "texture.wav"
    _write_wav_fixture(source)

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                granular_source=str(source),
                granular_density=15.0,
                granular_grain_length=0.3,
                granular_random_pitch=3.0,
                granular_random_pan=40.0,
                granular_random_grain_length=25.0,
                warp_amount=0.4,
                warp_mode="soft_clip",
            )
        ],
    )
    data = apply_spec(init_data, spec)

    osc0 = data["Oscillator0"]
    assert osc0["plainParams"]["kParamType"] == "kOsc_Granular"

    granular0 = osc0["GranularOsc0"]
    assert granular0["numChannels"] == 1
    assert granular0["sampleRate"] == 44100
    assert granular0["numFrames"] == 4410
    assert granular0["samplePathRelative"].startswith("User/serum-mcp/smp_")
    # kParamDensity/kParamGrainLength store the RAW value, NOT what
    # Serum's DENS/LENGTH knobs display -- confirmed live 2026-07-30 by
    # reading back real Serum-saved values for known knob positions (see
    # schema.GRANULAR_DENSITY_CURVE_DIVISOR's module comment). 15.0
    # displayed density -> 15**4/810 raw; 0.3 displayed grain length ->
    # 0.3/1000 raw exactly.
    assert granular0["plainParams"]["kParamDensity"] == pytest.approx(15.0**4 / 810.0)
    assert granular0["plainParams"]["kParamGrainLength"] == pytest.approx(0.0003)
    assert granular0["plainParams"]["kParamRandomPitch"] == 3.0
    assert granular0["plainParams"]["kParamRandomPan"] == 40.0
    assert granular0["plainParams"]["kParamRandomGrainLength"] == 25.0
    assert granular0["plainParams"]["kParamWarp"] == 0.4
    assert granular0["plainParams"]["kParamWarpMenu"] == "kDistSoftClip"

    written_file = samples_dir / granular0["samplePathRelative"]
    assert written_file.exists()
    assert written_file.read_bytes() == source.read_bytes()

    # WTOsc0 must be left alone, same reasoning as the SampleOsc test above.
    assert osc0["WTOsc0"] == init_data["Oscillator0"]["WTOsc0"]

    extracted = extract_spec(data)
    ex_osc = extracted.oscillators[0]
    assert ex_osc.granular_source is not None
    assert ex_osc.granular_density == pytest.approx(15.0)
    assert ex_osc.granular_grain_length == pytest.approx(0.3)
    assert ex_osc.granular_random_pitch == 3.0
    assert ex_osc.granular_random_pan == 40.0
    assert ex_osc.granular_random_grain_length == 25.0
    assert ex_osc.warp_amount == 0.4
    assert ex_osc.warp_mode == "soft_clip"


def test_granular_rare_params_2026_08_01_round_trip(init_data, tables_dir, samples_dir, tmp_path):
    """8 more GranularOsc params wired 2026-08-01 (random_offset, loop,
    jump_start, reverse, length_key_track, max_grains, random_window_amount/
    skew) -- always written explicitly, same low-risk pattern as
    random_pitch/pan/grain_length above (no omit-at-default logic, so no
    risk of the beat_sync-class presence bug found elsewhere this
    session)."""
    source = tmp_path / "texture2.wav"
    _write_wav_fixture(source)

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                granular_source=str(source),
                granular_random_offset=20.0,
                granular_loop=False,
                granular_jump_start=True,
                granular_reverse=True,
                granular_length_key_track=True,
                granular_max_grains=32.0,
                granular_random_window_amount=15.0,
                granular_random_window_skew=10.0,
            )
        ],
    )
    data = apply_spec(init_data, spec)

    pp = data["Oscillator0"]["GranularOsc0"]["plainParams"]
    assert pp["kParamRandomOffset"] == 20.0
    assert pp["kParamLoopGrains"] == 0.0
    assert pp["kParamJumpStartGrains"] == 1.0
    assert pp["kParamGrainReverse"] == 1.0
    assert pp["kParamLengthKeyTrack"] == 1.0
    assert pp["kParamMaxNumGrains"] == 32.0
    assert pp["kParamRandomWindowAmount"] == 15.0
    assert pp["kParamRandomWindowSkew"] == 10.0

    extracted = extract_spec(data)
    ex_osc = extracted.oscillators[0]
    assert ex_osc.granular_random_offset == 20.0
    assert ex_osc.granular_loop is False
    assert ex_osc.granular_jump_start is True
    assert ex_osc.granular_reverse is True
    assert ex_osc.granular_length_key_track is True
    assert ex_osc.granular_max_grains == 32.0
    assert ex_osc.granular_random_window_amount == 15.0
    assert ex_osc.granular_random_window_skew == 10.0


def test_spectral_source_writes_spectralosc_and_engine_selector(
    init_data, tables_dir, samples_dir, tmp_path
):
    """SpectralOsc -- decoded 2026-07-30 via a 53-preset corpus survey and
    VST3 binary string mining (see docs/PARAMETER_SCHEMA.md item 3). Also
    structurally identical to SampleOsc's file-reference shape, plus a
    `flex` curve sibling -- a generated one always gets the exact
    flat/neutral sentinel 24/25 real no-curve instances use (curve
    GENERATION isn't implemented, see PARAMETER_SCHEMA.md item 4).
    warp_mode='kGate' (a raw Serum name, not in SIMPLE_WARP_MODES) exercises
    the documented passthrough for SpectralOsc's own much larger warp
    vocabulary."""
    source = tmp_path / "drone.wav"
    _write_wav_fixture(source)

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                spectral_source=str(source),
                spectral_warp_freq_lo=100.0,
                spectral_warp_freq_hi=8000.0,
                spectral_filter_shift=25.0,
                spectral_filter_wet=80.0,
                warp_amount=0.6,
                warp_mode="kGate",
            )
        ],
    )
    data = apply_spec(init_data, spec)

    osc0 = data["Oscillator0"]
    assert osc0["plainParams"]["kParamType"] == "kOsc_Spectral"

    spectral0 = osc0["SpectralOsc0"]
    assert spectral0["numChannels"] == 1
    assert spectral0["sampleRate"] == 44100
    assert spectral0["numFrames"] == 4410
    assert spectral0["samplePathRelative"].startswith("User/serum-mcp/smp_")
    assert spectral0["plainParams"]["kParamFreqLo"] == 100.0
    assert spectral0["plainParams"]["kParamFreqHi"] == 8000.0
    assert spectral0["plainParams"]["kParamSpecFltShift"] == 25.0
    assert spectral0["plainParams"]["kParamSpecFltWetDry"] == 80.0
    assert spectral0["plainParams"]["kParamWarp"] == 0.6
    assert spectral0["plainParams"]["kParamWarpMenu"] == "kGate"
    assert spectral0["flex"] == {
        "numPoints": 1,
        "xVals": [0.0, 1.0],
        "yVals": [0.5, 0.5],
        "curveVals": [0.5, 0.5],
    }

    written_file = samples_dir / spectral0["samplePathRelative"]
    assert written_file.exists()
    assert written_file.read_bytes() == source.read_bytes()

    assert osc0["WTOsc0"] == init_data["Oscillator0"]["WTOsc0"]

    extracted = extract_spec(data)
    ex_osc = extracted.oscillators[0]
    assert ex_osc.spectral_source is not None
    assert ex_osc.spectral_warp_freq_lo == 100.0
    assert ex_osc.spectral_warp_freq_hi == 8000.0
    assert ex_osc.spectral_filter_shift == 25.0
    assert ex_osc.spectral_filter_wet == 80.0
    assert ex_osc.warp_amount == 0.6
    assert ex_osc.warp_mode == "kGate"


def test_multisample_source_writes_curated_instrument_and_engine_selector(init_data, tables_dir):
    """MultiSampleOsc -- decoded 2026-07-31 via a 246-preset corpus survey
    (see docs/PARAMETER_SCHEMA.md item 3). Unlike SampleOsc/GranularOsc/
    SpectralOsc (a single user-provided audio file), its real structure is
    a full SFZ multisample keyzone mapping too complex to build from an
    arbitrary file this round -- so this references a CURATED real Factory
    instrument verbatim (embedded_sfz/files confirmed byte-identical across
    every real preset using the same instrument), no file copy needed."""
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                multisample_source="choir_ah",
                multisample_env_attack=0.05,
                multisample_env_decay=0.5,
                multisample_env_release=1.5,
                warp_amount=0.3,
                warp_mode="soft_clip",
            )
        ],
    )
    data = apply_spec(init_data, spec)

    osc0 = data["Oscillator0"]
    assert osc0["plainParams"]["kParamType"] == "kOsc_MultiSample"

    ms0 = osc0["MultiSampleOsc0"]
    assert ms0["sfzPathRelative"] == "Factory/Choir/Ah High.sfz"
    assert ms0["embedded_sfz"].startswith("// SFZ Generated by libSFZ")
    assert len(ms0["files"]) == 9
    assert ms0["plainParams"]["kParamEnvAttack"] == 0.05
    assert ms0["plainParams"]["kParamEnvDecay"] == 0.5
    assert ms0["plainParams"]["kParamEnvRelease"] == 1.5
    assert ms0["plainParams"]["kParamWarp"] == 0.3
    assert ms0["plainParams"]["kParamWarpMenu"] == "kDistSoftClip"

    # WTOsc0 must be left alone, same reasoning as every other alternate
    # engine's own test.
    assert osc0["WTOsc0"] == init_data["Oscillator0"]["WTOsc0"]

    extracted = extract_spec(data)
    ex_osc = extracted.oscillators[0]
    assert ex_osc.multisample_source == "choir_ah"
    assert ex_osc.multisample_env_attack == 0.05
    assert ex_osc.multisample_env_decay == 0.5
    assert ex_osc.multisample_env_release == 1.5
    assert ex_osc.warp_amount == 0.3
    assert ex_osc.warp_mode == "soft_clip"


def test_multisample_source_6_new_instruments_round_trip(init_data):
    """6 more curated instruments added 2026-08-01 (extracted the same way
    as choir_ah/synth_sid/guitar_ac/violins, mechanically from real Factory
    presets, no reverse-engineering needed) -- one round-trip check per
    instrument is enough given they all go through the identical code path,
    just confirming each one's data actually made it into the schema
    correctly (right sfz path, non-empty files, round-trips)."""
    expected = {
        "piano_grand": "Factory/Keys/Baby Grand Piano.sfz",
        "strings_full": "Factory/Strings/Full Strings LE.sfz",
        "brass_french_horn": "Factory/Winds/French Horns.sfz",
        "synth_pad_superjx": "Factory/Synth/SuperJX 4 Chorus Pad.sfz",
        "mallet_balafon": "Factory/Mallet/Balafon.sfz",
        "epiano_suitcase": "Factory/Keys/Elec.Piano Suitcase.sfz",
    }
    for name, sfz_path in expected.items():
        spec = PresetSpec(
            name="X",
            description="",
            oscillators=[OscillatorSpec(enabled=True, multisample_source=name)],
        )
        data = apply_spec(init_data, spec)
        ms0 = data["Oscillator0"]["MultiSampleOsc0"]
        assert ms0["sfzPathRelative"] == sfz_path
        assert len(ms0["files"]) > 0

        extracted = extract_spec(data)
        assert extracted.oscillators[0].multisample_source == name


def test_unknown_multisample_source_rejected(init_data):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, multisample_source="not_a_real_instrument")],
    )
    with pytest.raises(ValueError, match="unknown multisample_source"):
        apply_spec(init_data, spec)


def test_editing_a_spectral_oscillator_preserves_its_real_curve(
    init_data, tables_dir, samples_dir, tmp_path
):
    """A real (non-trivial) flex curve on an existing SpectralOsc must
    survive an edit_preset call that touches the same oscillator's other
    fields -- the flat sentinel is only written when nothing is there yet."""
    source = tmp_path / "drone.wav"
    _write_wav_fixture(source)

    real_curve = {
        "numPoints": 3,
        "xVals": [0.0, 0.4, 0.7, 1.0],
        "yVals": [0.5, 0.9, 0.2, 0.5],
        "curveVals": [0.5, 0.5, 0.5, 0.5],
    }
    init_data["Oscillator0"] = {
        "plainParams": {"kParamType": "kOsc_Spectral"},
        "SpectralOsc0": {
            "plainParams": {"kParamWarp": 0.1},
            "flex": real_curve,
            "samplePathRelative": "User/serum-mcp/smp_existing.wav",
            "numFrames": 4410,
            "sampleRate": 44100,
            "numChannels": 1,
        },
    }
    (samples_dir / "User" / "serum-mcp").mkdir(parents=True, exist_ok=True)
    (samples_dir / "User" / "serum-mcp" / "smp_existing.wav").write_bytes(source.read_bytes())

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                spectral_source=str(samples_dir / "User" / "serum-mcp" / "smp_existing.wav"),
                warp_amount=0.9,
            )
        ],
    )
    data = apply_spec(init_data, spec)

    assert data["Oscillator0"]["SpectralOsc0"]["flex"] == real_curve
    assert data["Oscillator0"]["SpectralOsc0"]["plainParams"]["kParamWarp"] == 0.9


def test_sample_playback_source_centers_imbalanced_stereo_by_default(
    init_data, tables_dir, samples_dir, tmp_path
):
    source = tmp_path / "guitar.wav"
    _write_stereo_wav_fixture(source, left_amp=0.8, right_amp=0.4)

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, sample_playback_source=str(source))],
    )
    data = apply_spec(init_data, spec)

    sample0 = data["Oscillator0"]["SampleOsc0"]
    written_file = samples_dir / sample0["samplePathRelative"]
    assert written_file.exists()
    # Re-encoded/corrected, not a verbatim copy of the imbalanced source.
    assert written_file.read_bytes() != source.read_bytes()


def test_sample_playback_source_center_pan_false_copies_verbatim(
    init_data, tables_dir, samples_dir, tmp_path
):
    source = tmp_path / "guitar.wav"
    _write_stereo_wav_fixture(source, left_amp=0.8, right_amp=0.4)

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True, sample_playback_source=str(source), sample_center_pan=False
            )
        ],
    )
    data = apply_spec(init_data, spec)

    sample0 = data["Oscillator0"]["SampleOsc0"]
    written_file = samples_dir / sample0["samplePathRelative"]
    assert written_file.read_bytes() == source.read_bytes()


def test_sample_playback_source_dedup_reuses_copy(init_data, tables_dir, samples_dir, tmp_path):
    source = tmp_path / "kick.wav"
    _write_wav_fixture(source)
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, sample_playback_source=str(source))],
    )

    data1 = apply_spec(init_data, spec)
    data2 = apply_spec(init_data, spec)

    path1 = data1["Oscillator0"]["SampleOsc0"]["samplePathRelative"]
    path2 = data2["Oscillator0"]["SampleOsc0"]["samplePathRelative"]
    assert path1 == path2
    assert len(list((samples_dir / "User" / "serum-mcp").iterdir())) == 1


def test_sample_playback_source_loop_forward_writes_loop_params(
    init_data, tables_dir, samples_dir, tmp_path
):
    source = tmp_path / "pad.wav"
    _write_wav_fixture(source)
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                sample_playback_source=str(source),
                sample_loop="forward",
                sample_loop_start=10.0,
                sample_loop_end=90.0,
                sample_loop_crossfade=5.0,
            )
        ],
    )
    data = apply_spec(init_data, spec)
    pp = data["Oscillator0"]["plainParams"]
    assert pp["kParamLoopMode"] == "kForward"
    assert pp["kParamLoopStart"] == 10.0
    assert pp["kParamLoopEnd"] == 90.0
    assert pp["kParamLoopCrossfade"] == 5.0


def test_sample_playback_source_missing_file_rejected(init_data, tables_dir, samples_dir):
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, sample_playback_source="/no/such/file.wav")],
    )
    with pytest.raises(ValueError, match="does not exist"):
        apply_spec(init_data, spec)


def test_sample_playback_source_rejects_unsupported_extension(
    init_data, tables_dir, samples_dir, tmp_path
):
    source = tmp_path / "kick.flac"
    source.write_bytes(b"fLaC not a real flac but has the right extension")
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, sample_playback_source=str(source))],
    )
    with pytest.raises(ValueError, match="unsupported extension"):
        apply_spec(init_data, spec)


def test_sample_playback_source_unchanged_reference_skips_reprocessing(
    init_data, tables_dir, samples_dir
):
    """Found live editing real Factory content: Serum's own factory sample
    library is almost entirely .flac, which copy_sample_to_library can't
    ingest (no FLAC decoder in this project). extract_spec reconstructs
    sample_playback_source as an absolute path built from the preset's own
    existing samplePathRelative -- so ANY apply_spec call that includes an
    oscillator whose sample reference hasn't actually changed (e.g. just to
    preserve a later oscillator's list position during an edit) must not
    try to re-copy/re-validate that file. A .flac reference that's already
    the existing SampleOsc0 content must round-trip untouched instead of
    raising "unsupported extension"."""
    existing_relative = "Factory/Bass/Clean 808.flac"
    absolute = samples_dir / existing_relative
    data = copy.deepcopy(init_data)
    data["Oscillator0"] = {
        "plainParams": {"kParamType": "kOsc_Sample"},
        "SampleOsc0": {
            "samplePathRelative": existing_relative,
            "numFrames": 44100,
            "sampleRate": 44100,
            "numChannels": 1,
            "plainParams": {"kParamWarp": 0.0, "kParamWarpMenu": "kFM_OSC"},
        },
    }

    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[OscillatorSpec(enabled=True, sample_playback_source=str(absolute))],
    )
    new_data = apply_spec(data, spec)

    sample_osc = new_data["Oscillator0"]["SampleOsc0"]
    assert sample_osc["samplePathRelative"] == existing_relative
    assert sample_osc["numFrames"] == 44100
    assert sample_osc["sampleRate"] == 44100
    assert sample_osc["numChannels"] == 1


def test_sample_playback_source_takes_priority_over_wavetable_fields(
    init_data, tables_dir, samples_dir, tmp_path
):
    """sample_playback_source + custom_harmonics/wavetable both set at once
    must use the sample engine and never touch the wavetable-synthesis path
    (which would otherwise raise/write unnecessarily)."""
    source = tmp_path / "kick.wav"
    _write_wav_fixture(source)
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                sample_playback_source=str(source),
                wavetable="acid",
                custom_harmonics=[[1.0]],
            )
        ],
    )
    data = apply_spec(init_data, spec)
    assert data["Oscillator0"]["plainParams"]["kParamType"] == "kOsc_Sample"
    assert "SampleOsc0" in data["Oscillator0"]


def test_sample_playback_source_round_trips_through_introspection(
    init_data, tables_dir, samples_dir, tmp_path
):
    source = tmp_path / "kick.wav"
    _write_wav_fixture(source)
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                sample_playback_source=str(source),
                warp_amount=0.4,
                warp_mode="soft_clip",
            )
        ],
    )
    data = apply_spec(init_data, spec)

    extracted = extract_spec(data)
    osc0 = extracted.oscillators[0]
    assert osc0.sample_playback_source is not None
    written_path = Path(osc0.sample_playback_source)
    assert written_path.is_file()
    assert written_path.read_bytes() == source.read_bytes()
    assert osc0.warp_amount == 0.4
    assert osc0.warp_mode == "soft_clip"
    assert osc0.sample_loop == "off"
    # WT-only field must not leak a stale/misleading value.
    assert osc0.wavetable == "default"


def test_sample_playback_source_loop_round_trips_through_introspection(
    init_data, tables_dir, samples_dir, tmp_path
):
    source = tmp_path / "pad.wav"
    _write_wav_fixture(source)
    spec = PresetSpec(
        name="X",
        description="",
        oscillators=[
            OscillatorSpec(
                enabled=True,
                sample_playback_source=str(source),
                sample_loop="ping_pong",
                sample_loop_start=15.0,
                sample_loop_end=85.0,
                sample_loop_crossfade=8.0,
            )
        ],
    )
    data = apply_spec(init_data, spec)

    extracted = extract_spec(data)
    osc0 = extracted.oscillators[0]
    assert osc0.sample_loop == "ping_pong"
    assert osc0.sample_loop_start == 15.0
    assert osc0.sample_loop_end == 85.0
    assert osc0.sample_loop_crossfade == 8.0


@pytest.mark.parametrize("engine", ["kOsc_MultiSample", "kOsc_Spectral"])
def test_resubmitting_an_oscillator_with_no_named_source_keeps_its_engine(init_data, engine):
    """extract_spec can't name an uncurated multisample instrument or a
    spectral oscillator with no file, so the oscillator reads back with no
    source. Resubmitting it must not flip the slot to the wavetable engine."""
    init_data["Oscillator1"]["plainParams"] = {"kParamEnable": 1.0, "kParamType": engine}
    current = extract_spec(init_data).oscillators[:2]
    current[1] = current[1].model_copy(update={"semitone": 7.0})

    data = apply_spec(init_data, PresetSpec(name="X", description="", oscillators=current))

    assert data["Oscillator1"]["plainParams"]["kParamType"] == engine
    assert data["Oscillator1"]["plainParams"]["kParamPitch"] == 7.0


def _osc_with(**kwargs) -> PresetSpec:
    return PresetSpec(name="X", description="", oscillators=[OscillatorSpec(**kwargs)])


@pytest.mark.parametrize(
    ("first", "second", "module", "key"),
    [
        (_osc_with(octave=-1.0), _osc_with(octave=0.0), "Oscillator0", "kParamOctave"),
        (_osc_with(semitone=7.0), _osc_with(semitone=0.0), "Oscillator0", "kParamPitch"),
        (_osc_with(volume=0.5), _osc_with(volume=0.75), "Oscillator0", "kParamVolume"),
        (
            PresetSpec(name="X", description="", filters=[FilterSpec(resonance=60.0)]),
            PresetSpec(name="X", description="", filters=[FilterSpec(resonance=10.0)]),
            "VoiceFilter0",
            "kParamReso",
        ),
        (
            PresetSpec(name="X", description="", lfos=[LfoSpec(rate=4.0)]),
            PresetSpec(name="X", description="", lfos=[LfoSpec(rate=0.0)]),
            "LFO0",
            "kParamRate",
        ),
        (
            PresetSpec(name="X", description="", envelopes=[EnvelopeSpec(hold=1.0)]),
            PresetSpec(name="X", description="", envelopes=[EnvelopeSpec(hold=0.0)]),
            "Env0",
            "kParamHold",
        ),
    ],
)
def test_editing_a_value_back_to_its_default_resets_it(init_data, first, second, module, key):
    """Defaults are omitted from writes (absent key = Serum's own default),
    so an edit back to the default used to write nothing and the old value
    survived. Resetting must remove the stored key instead."""
    edited = apply_spec(apply_spec(init_data, first), second)

    plain_params = edited[module]["plainParams"]
    assert key not in plain_params


def test_editing_sub_shape_back_to_saw_resets_it(init_data):
    def sub(shape: str) -> PresetSpec:
        oscillators = [OscillatorSpec() for _ in range(4)] + [OscillatorSpec(sub_shape=shape)]
        return PresetSpec(name="X", description="", oscillators=oscillators)

    edited = apply_spec(apply_spec(init_data, sub("triangle")), sub("saw"))

    assert "kParamShape" not in edited["Oscillator4"]["SubOsc4"]["plainParams"]


def test_editing_global_mono_back_to_default_resets_it(init_data):
    def mono(on: bool) -> PresetSpec:
        return PresetSpec(name="X", description="", **{"global": GlobalSpec(mono=on)})

    edited = apply_spec(apply_spec(init_data, mono(True)), mono(False))

    assert "kParamMonoToggle" not in edited["Global0"]["plainParams"]


def test_writing_a_default_keeps_an_explicit_default_already_stored(init_data):
    """Only a stored NON-default value is removed: a key Serum itself saved
    at the default value stays as it was."""
    init_data["Oscillator0"]["plainParams"] = {"kParamOctave": 0.0}

    edited = apply_spec(init_data, _osc_with(octave=0.0))

    assert edited["Oscillator0"]["plainParams"]["kParamOctave"] == 0.0
