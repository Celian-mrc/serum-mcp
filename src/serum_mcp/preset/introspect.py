"""Read a raw CBOR payload back into a semantic
:class:`~serum_mcp.generation.spec.PresetSpec`.

The inverse of :func:`serum_mcp.preset.mapping.apply_spec`. Used to give the
LLM a compact, semantic view of an existing preset when editing it, and to
power ``describe_preset``. Missing/`"default"`-sentinel values fall back to
the confirmed defaults recorded in :mod:`.schema`.
"""

from __future__ import annotations

from typing import Any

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
    MacroSpec,
    ModRouteSpec,
    OscillatorSpec,
    PresetSpec,
    VoiceUnisonSpec,
)

from . import schema

_REVERSE_FILTER_TYPES = {v: k for k, v in schema.SIMPLE_FILTER_TYPES.items()}
_REVERSE_WARP_MODES = {v: k for k, v in schema.SIMPLE_WARP_MODES.items()}
_REVERSE_ARP_SHAPES = {v: k for k, v in schema.SIMPLE_ARP_SHAPES.items()}
_REVERSE_WAVETABLES = {wt.relative_path: name for name, wt in schema.SIMPLE_WAVETABLES.items()}
_REVERSE_MULTISAMPLE_INSTRUMENTS = {
    ms.sfz_path_relative: name for name, ms in schema.MULTISAMPLE_INSTRUMENTS.items()
}
_REVERSE_SAMPLE_LOOP_MODES = {v: k for k, v in schema.SIMPLE_SAMPLE_LOOP_MODES.items()}
_REVERSE_LFO_TYPES = {v: k for k, v in schema.SIMPLE_LFO_TYPES.items()}
_REVERSE_MOD_SOURCE_IDS = {v: k for k, v in schema.MOD_SOURCE_IDS.items()}
_REVERSE_MOD_DEST_TARGETS = {
    (d.dest_type, d.dest_id, d.param_name): name for name, d in schema.MOD_DEST_TARGETS.items()
}


def _resolve(plain_params: Any, key: str, param_defs: dict[str, schema.ParamDef]) -> Any:
    default = param_defs[key].default
    if not isinstance(plain_params, dict):
        return default
    return plain_params.get(key, default)


def _sub_plain_params(container: dict[str, Any], key: str) -> Any:
    sub = container.get(key)
    return sub.get("plainParams") if isinstance(sub, dict) else None


def count_unmodeled_fx_units(data: dict[str, Any]) -> int:
    """How many entries across FXRack0/1/2 are a KNOWN FX type ID (in
    FX_TYPE_IDS) with no FX_PARAMS schema entry, which :func:`extract_spec`
    silently skips rather than crashing on. All 16 currently-known FX types
    are fully modeled as of 2026-07-30 (FXSplit/FXSplit3/FXSplitMS -- once
    the last unmodeled ones, assumed to need a nested/recursive FxUnitSpec --
    turned out to have an ordinary flat plainParams dict after all, see
    docs/PARAMETER_SCHEMA.md item 5), so this should always return 0 against
    real content today; it stays in place as a safety net for a genuinely
    NEW FX type Xfer adds in a future Serum version, before this project
    catches up and adds its schema. An entirely UNKNOWN type ID (not even in
    FX_TYPE_IDS) is a different, ungracefully-unrecoverable case -- also
    skipped by extract_spec, but not counted here since there's no type name
    to report it under."""
    count = 0
    for rack_key in ("FXRack0", "FXRack1", "FXRack2"):
        for entry in (data.get(rack_key, {}) or {}).get("FX", []) or []:
            fx_name = schema.FX_TYPE_IDS.get(entry.get("type"))
            if fx_name is not None and fx_name in entry and fx_name not in schema.FX_PARAMS:
                count += 1
    return count


# Coarsest-first: straight subdivisions down to 64th notes, plus their
# triplet counterparts. Used to find the coarsest grid that explains a real
# preset's note timing/lengths within _ARP_GRID_TOLERANCE, rather than an
# exact GCD -- found live, a real preset's raw values include both genuine
# floating-point serialization noise around a clean value (e.g. 0.5,
# 0.49999999999999734, 0.5000000000000027 all meaning "half a beat") AND
# at least one genuinely non-gridded/"humanized" timestamp
# (0.4411764705882355, no clean musical fraction) in the same clip -- an
# exact-GCD approach is far too sensitive to either and can infer an
# absurdly fine step size (one real preset blew up to 62500 step-units for
# a single note this way).
_ARP_STEP_CANDIDATES: tuple[float, ...] = (
    1.0,
    0.5,
    1 / 3,
    0.25,
    1 / 6,
    0.125,
    1 / 12,
    0.0625,
    1 / 24,
    0.03125,
)
_ARP_GRID_TOLERANCE_BEATS = 0.01


def _infer_step_beats(values: list[float]) -> float:
    """Coarsest candidate step size (see ``_ARP_STEP_CANDIDATES``) that
    explains every value within ``_ARP_GRID_TOLERANCE_BEATS`` -- falls back
    to the finest candidate (accepting some rounding) if a value is
    genuinely free-timed and fits no candidate grid well."""
    for candidate in _ARP_STEP_CANDIDATES:
        if all(
            abs(v - round(v / candidate) * candidate) < _ARP_GRID_TOLERANCE_BEATS for v in values
        ):
            return candidate
    return _ARP_STEP_CANDIDATES[-1]


def _infer_arp_pattern(clip: Any) -> tuple[list[ArpPatternNoteSpec], float] | None:
    """Reconstruct ``(notes, step_beats)`` from a real ``ArpClip0.clip``
    dict's ``notes`` list (``shape='Pattern'`` only). Returns None if there
    are no real notes to reconstruct. See ``_infer_step_beats`` for how the
    grid is chosen; a note whose own timing doesn't fit that grid exactly
    still gets rounded to the nearest step rather than raising, since this
    project only ever generates grid-quantized patterns to begin with (see
    ``ArpPatternNoteSpec``) -- round-tripping such a preset accepts a small,
    documented precision loss on that specific note rather than failing.
    """
    notes_raw = clip.get("notes") if isinstance(clip, dict) else None
    if not notes_raw:
        return None

    values = [
        v for n in notes_raw for v in (n.get("timeStamp", 0.0), n.get("length", 0.0)) if v > 0
    ]
    if not values:
        return None
    step_beats = _infer_step_beats(values)

    notes = [
        ArpPatternNoteSpec(
            step=round(n.get("timeStamp", 0.0) / step_beats),
            note_offset=int(n.get("noteNum", 0)),
            length_steps=max(round(n.get("length", 0.0) / step_beats), 1),
        )
        for n in notes_raw
    ]
    return notes, step_beats


def is_oscillator_enabled(data: dict[str, Any], index: int) -> bool:
    """Whether oscillator slot ``index`` is on. When the key is absent only
    Osc A (index 0) is: schema.OSCILLATOR_PARAMS records the common case
    (off), and the per-slot exception lives here."""
    pp = (data.get(f"Oscillator{index}", {}) or {}).get("plainParams")
    enabled = pp.get("kParamEnable") if isinstance(pp, dict) else None
    return index == 0 if enabled is None else bool(enabled)


def extract_spec(data: dict[str, Any]) -> PresetSpec:
    """Best-effort reconstruction of a :class:`PresetSpec` from raw preset data."""
    _reverse_sub_shapes = {v: k for k, v in schema.SIMPLE_SUB_SHAPES.items()}

    oscillators = []
    for i in range(5):
        container = data.get(f"Oscillator{i}", {}) or {}
        pp = container.get("plainParams")
        enabled = is_oscillator_enabled(data, i)

        kwargs: dict[str, Any] = dict(
            enabled=enabled,
            octave=_resolve(pp, "kParamOctave", schema.OSCILLATOR_PARAMS),
            semitone=_resolve(pp, "kParamPitch", schema.OSCILLATOR_PARAMS),
            fine=_resolve(pp, "kParamFine", schema.OSCILLATOR_PARAMS),
            volume=_resolve(pp, "kParamVolume", schema.OSCILLATOR_PARAMS),
            pan=_resolve(pp, "kParamPan", schema.OSCILLATOR_PARAMS),
            unison=_resolve(pp, "kParamUnison", schema.OSCILLATOR_PARAMS),
            detune=_resolve(pp, "kParamDetune", schema.OSCILLATOR_PARAMS),
        )
        if i in (0, 1, 2):
            engine = _resolve(pp, "kParamType", schema.OSCILLATOR_PARAMS)
            if engine == "kOsc_Sample":
                sample_container = container.get(f"SampleOsc{i}") or {}
                sample_pp = sample_container.get("plainParams")
                kwargs["warp_amount"] = _resolve(sample_pp, "kParamWarp", schema.SAMPLEOSC_PARAMS)
                raw_warp_mode = _resolve(sample_pp, "kParamWarpMenu", schema.SAMPLEOSC_PARAMS)
                kwargs["warp_mode"] = _REVERSE_WARP_MODES.get(raw_warp_mode, raw_warp_mode)

                raw_sample_path = sample_container.get("samplePathRelative")
                if raw_sample_path:
                    try:
                        kwargs["sample_playback_source"] = str(
                            config.get_samples_dir() / raw_sample_path
                        )
                    except config.SamplesFolderNotFoundError:
                        # Introspection must still succeed even if the
                        # Samples folder isn't configured/resolvable in the
                        # current environment (e.g. describe_preset run
                        # somewhere without SERUM_SAMPLES_PATH set) -- the
                        # relative reference still round-trips in the raw
                        # data either way, this just can't show it as a
                        # ready-to-reuse absolute path.
                        pass

                raw_loop_mode = pp.get("kParamLoopMode") if isinstance(pp, dict) else None
                if raw_loop_mode:
                    kwargs["sample_loop"] = _REVERSE_SAMPLE_LOOP_MODES.get(
                        raw_loop_mode, raw_loop_mode
                    )
                    kwargs["sample_loop_start"] = _resolve(
                        pp, "kParamLoopStart", schema.OSCILLATOR_PARAMS
                    )
                    kwargs["sample_loop_end"] = _resolve(
                        pp, "kParamLoopEnd", schema.OSCILLATOR_PARAMS
                    )
                    kwargs["sample_loop_crossfade"] = _resolve(
                        pp, "kParamLoopCrossfade", schema.OSCILLATOR_PARAMS
                    )
            elif engine == "kOsc_Granular":
                granular_container = container.get(f"GranularOsc{i}") or {}
                granular_pp = granular_container.get("plainParams")
                kwargs["warp_amount"] = _resolve(
                    granular_pp, "kParamWarp", schema.GRANULAROSC_PARAMS
                )
                raw_warp_mode = _resolve(granular_pp, "kParamWarpMenu", schema.GRANULAROSC_PARAMS)
                kwargs["warp_mode"] = _REVERSE_WARP_MODES.get(raw_warp_mode, raw_warp_mode)
                # kParamDensity/kParamGrainLength store the RAW value, not
                # what Serum's UI displays -- invert the confirmed curves
                # (see schema.GRANULAR_DENSITY_CURVE_DIVISOR's module
                # comment) so extract_spec reports the same number a user
                # would see in Serum, matching every other already-modeled
                # param's convention.
                raw_density = _resolve(granular_pp, "kParamDensity", schema.GRANULAROSC_PARAMS)
                kwargs["granular_density"] = (
                    raw_density * schema.GRANULAR_DENSITY_CURVE_DIVISOR
                ) ** 0.25
                raw_grain_length = _resolve(
                    granular_pp, "kParamGrainLength", schema.GRANULAROSC_PARAMS
                )
                kwargs["granular_grain_length"] = (
                    raw_grain_length * schema.GRANULAR_GRAIN_LENGTH_DIVISOR
                )
                kwargs["granular_random_pitch"] = _resolve(
                    granular_pp, "kParamRandomPitch", schema.GRANULAROSC_PARAMS
                )
                kwargs["granular_random_pan"] = _resolve(
                    granular_pp, "kParamRandomPan", schema.GRANULAROSC_PARAMS
                )
                kwargs["granular_random_grain_length"] = _resolve(
                    granular_pp, "kParamRandomGrainLength", schema.GRANULAROSC_PARAMS
                )
                kwargs["granular_random_offset"] = _resolve(
                    granular_pp, "kParamRandomOffset", schema.GRANULAROSC_PARAMS
                )
                kwargs["granular_loop"] = bool(
                    _resolve(granular_pp, "kParamLoopGrains", schema.GRANULAROSC_PARAMS)
                )
                kwargs["granular_jump_start"] = bool(
                    _resolve(granular_pp, "kParamJumpStartGrains", schema.GRANULAROSC_PARAMS)
                )
                kwargs["granular_reverse"] = bool(
                    _resolve(granular_pp, "kParamGrainReverse", schema.GRANULAROSC_PARAMS)
                )
                kwargs["granular_length_key_track"] = bool(
                    _resolve(granular_pp, "kParamLengthKeyTrack", schema.GRANULAROSC_PARAMS)
                )
                kwargs["granular_max_grains"] = _resolve(
                    granular_pp, "kParamMaxNumGrains", schema.GRANULAROSC_PARAMS
                )
                kwargs["granular_random_window_amount"] = _resolve(
                    granular_pp, "kParamRandomWindowAmount", schema.GRANULAROSC_PARAMS
                )
                kwargs["granular_random_window_skew"] = _resolve(
                    granular_pp, "kParamRandomWindowSkew", schema.GRANULAROSC_PARAMS
                )

                raw_granular_path = granular_container.get("samplePathRelative")
                if raw_granular_path:
                    try:
                        kwargs["granular_source"] = str(
                            config.get_samples_dir() / raw_granular_path
                        )
                    except config.SamplesFolderNotFoundError:
                        # Same reasoning as sample_playback_source above --
                        # introspection must still succeed without a
                        # resolvable Samples folder.
                        pass
            elif engine == "kOsc_Spectral":
                spectral_container = container.get(f"SpectralOsc{i}") or {}
                spectral_pp = spectral_container.get("plainParams")
                kwargs["warp_amount"] = _resolve(
                    spectral_pp, "kParamWarp", schema.SPECTRALOSC_PARAMS
                )
                raw_warp_mode = _resolve(spectral_pp, "kParamWarpMenu", schema.SPECTRALOSC_PARAMS)
                # SpectralOsc's own warp vocabulary barely overlaps
                # SIMPLE_WARP_MODES -- _REVERSE_WARP_MODES.get falls through
                # to the raw 'kXxx' string unchanged for anything not in
                # that curated table, which is the correct/expected result
                # here (see OscillatorSpec.warp_mode's spectral_source note).
                kwargs["warp_mode"] = _REVERSE_WARP_MODES.get(raw_warp_mode, raw_warp_mode)
                kwargs["spectral_warp_freq_lo"] = _resolve(
                    spectral_pp, "kParamFreqLo", schema.SPECTRALOSC_PARAMS
                )
                kwargs["spectral_warp_freq_hi"] = _resolve(
                    spectral_pp, "kParamFreqHi", schema.SPECTRALOSC_PARAMS
                )
                kwargs["spectral_filter_shift"] = _resolve(
                    spectral_pp, "kParamSpecFltShift", schema.SPECTRALOSC_PARAMS
                )
                kwargs["spectral_filter_wet"] = _resolve(
                    spectral_pp, "kParamSpecFltWetDry", schema.SPECTRALOSC_PARAMS
                )

                raw_spectral_path = spectral_container.get("samplePathRelative")
                if raw_spectral_path:
                    try:
                        kwargs["spectral_source"] = str(
                            config.get_samples_dir() / raw_spectral_path
                        )
                    except config.SamplesFolderNotFoundError:
                        pass
            elif engine == "kOsc_MultiSample":
                multisample_container = container.get(f"MultiSampleOsc{i}") or {}
                multisample_pp = multisample_container.get("plainParams")
                kwargs["warp_amount"] = _resolve(
                    multisample_pp, "kParamWarp", schema.MULTISAMPLEOSC_PARAMS
                )
                raw_warp_mode = _resolve(
                    multisample_pp, "kParamWarpMenu", schema.MULTISAMPLEOSC_PARAMS
                )
                kwargs["warp_mode"] = _REVERSE_WARP_MODES.get(raw_warp_mode, raw_warp_mode)
                kwargs["multisample_env_attack"] = _resolve(
                    multisample_pp, "kParamEnvAttack", schema.MULTISAMPLEOSC_PARAMS
                )
                kwargs["multisample_env_decay"] = _resolve(
                    multisample_pp, "kParamEnvDecay", schema.MULTISAMPLEOSC_PARAMS
                )
                kwargs["multisample_env_release"] = _resolve(
                    multisample_pp, "kParamEnvRelease", schema.MULTISAMPLEOSC_PARAMS
                )
                # Only round-trips as a named multisample_source when it
                # matches one of the curated MULTISAMPLE_INSTRUMENTS exactly
                # (by sfzPathRelative) -- a real Factory instrument this
                # project hasn't curated, or a genuinely custom SFZ mapping,
                # extracts with no multisample_source set (same "only name
                # what we recognize safely" policy as every other curated
                # reference table in this project).
                raw_sfz_path = multisample_container.get("sfzPathRelative")
                if raw_sfz_path in _REVERSE_MULTISAMPLE_INSTRUMENTS:
                    kwargs["multisample_source"] = _REVERSE_MULTISAMPLE_INSTRUMENTS[raw_sfz_path]
            else:
                wt_container = container.get(f"WTOsc{i}") or {}
                wt_pp = wt_container.get("plainParams")
                kwargs["table_position"] = _resolve(wt_pp, "kParamTablePos", schema.WTOSC_PARAMS)
                kwargs["warp_amount"] = _resolve(wt_pp, "kParamWarp", schema.WTOSC_PARAMS)
                raw_warp_mode = _resolve(wt_pp, "kParamWarpMenu", schema.WTOSC_PARAMS)
                kwargs["warp_mode"] = _REVERSE_WARP_MODES.get(raw_warp_mode, raw_warp_mode)
                raw_path = wt_container.get("relativePathToWT")
                kwargs["wavetable"] = _REVERSE_WAVETABLES.get(raw_path, raw_path or "default")
                # kParamWarpMenu2's own ParamDef default ("kFM_OSC") isn't a
                # safe "absent" sentinel here (unlike LFO kParamType's None
                # default) -- check the raw dict directly so an oscillator
                # with no second warp lane at all doesn't get one invented.
                raw_warp_mode2 = wt_pp.get("kParamWarpMenu2") if isinstance(wt_pp, dict) else None
                if raw_warp_mode2 is not None:
                    kwargs["warp_mode2"] = _REVERSE_WARP_MODES.get(raw_warp_mode2, raw_warp_mode2)
                    kwargs["warp_amount2"] = _resolve(wt_pp, "kParamWarp2", schema.WTOSC_PARAMS)
                # kParamWarpVar2 is a DIFFERENT, sparser field than
                # kParamWarp2 -- same "check presence directly" reasoning.
                if isinstance(wt_pp, dict) and "kParamWarpVar2" in wt_pp:
                    kwargs["warp_var2"] = wt_pp["kParamWarpVar2"]
                # Absent is NOT the same as 0 for either phase control (Serum's
                # own default randomizes the phase) -- presence check, never
                # the ParamDef default.
                for spec_key, param_key in (
                    ("random_phase", "kParamRandomPhase"),
                    ("initial_phase", "kParamInitialPhase"),
                ):
                    if isinstance(wt_pp, dict) and param_key in wt_pp:
                        kwargs[spec_key] = wt_pp[param_key]
        elif i == 3:
            noise_pp = _sub_plain_params(container, f"NoiseOsc{i}")
            kwargs["noise_type"] = _resolve(noise_pp, "kParamNoiseType", schema.NOISEOSC_PARAMS)
        elif i == 4:
            sub_pp = _sub_plain_params(container, f"SubOsc{i}")
            raw_shape = _resolve(sub_pp, "kParamShape", schema.SUBOSC_PARAMS)
            kwargs["sub_shape"] = _reverse_sub_shapes.get(raw_shape, raw_shape)

        # RoutingSlot0-4 -- this oscillator's own input routing choice (see
        # OscillatorSpec.filter_routing / mapping.apply_spec). An absent
        # destination means the filters for Osc A (reported as None) but the
        # main output for every other slot, so an active one is reported as
        # what it really does.
        osc_routing_pp = (data.get(f"RoutingSlot{i}", {}) or {}).get("plainParams")
        if i > 0 and enabled:
            kwargs["filter_routing"] = "master"
        if isinstance(osc_routing_pp, dict):
            raw_osc_routing_dest = osc_routing_pp.get("kParamRoutingDest")
            if raw_osc_routing_dest is not None:
                kwargs["filter_routing"] = {
                    "kRoutingDestFilter": "filter",
                    "kRoutingDestMaster": "master",
                    "kRoutingDestDirect": "direct",
                    "kRoutingDestNone": "none",
                }.get(raw_osc_routing_dest)
            if "kParamFilterBalance" in osc_routing_pp:
                kwargs["filter_balance"] = osc_routing_pp["kParamFilterBalance"]
            if "kParamFXBus1Level" in osc_routing_pp:
                kwargs["fx_bus1_send"] = osc_routing_pp["kParamFXBus1Level"]
            if "kParamFXBus2Level" in osc_routing_pp:
                kwargs["fx_bus2_send"] = osc_routing_pp["kParamFXBus2Level"]

        oscillators.append(OscillatorSpec(**kwargs))

    filters = []
    for i in range(2):
        pp = (data.get(f"VoiceFilter{i}", {}) or {}).get("plainParams")
        raw_type = _resolve(pp, "kParamType", schema.VOICE_FILTER_PARAMS)
        # RoutingSlot5/RoutingSlot6 -- each filter's OWN output routing (see
        # FilterSpec.output_routing / mapping.apply_spec). Only extracted as
        # 'parallel'/'series' when EXPLICITLY set to that value -- absence
        # (Serum's real default, meaning parallel) round-trips as None so
        # re-applying an extracted spec doesn't start writing a key the
        # original file never had.
        routing_pp = (data.get(f"RoutingSlot{5 + i}", {}) or {}).get("plainParams")
        raw_routing_dest = (
            routing_pp.get("kParamRoutingDest") if isinstance(routing_pp, dict) else None
        )
        output_routing = {
            "kRoutingDestMaster": "parallel",
            "kRoutingDestFilter": "series",
        }.get(raw_routing_dest)
        filters.append(
            FilterSpec(
                enabled=bool(_resolve(pp, "kParamEnable", schema.VOICE_FILTER_PARAMS)),
                type=_REVERSE_FILTER_TYPES.get(raw_type, raw_type),
                cutoff=_resolve(pp, "kParamFreq", schema.VOICE_FILTER_PARAMS),
                resonance=_resolve(pp, "kParamReso", schema.VOICE_FILTER_PARAMS),
                drive=_resolve(pp, "kParamDrive", schema.VOICE_FILTER_PARAMS),
                stereo=_resolve(pp, "kParamStereo", schema.VOICE_FILTER_PARAMS),
                var=_resolve(pp, "kParamVar", schema.VOICE_FILTER_PARAMS),
                key_track=bool(_resolve(pp, "kParamKeyTrack", schema.VOICE_FILTER_PARAMS)),
                wet=_resolve(pp, "kParamWet", schema.VOICE_FILTER_PARAMS),
                level_out=_resolve(pp, "kParamLevelOut", schema.VOICE_FILTER_PARAMS),
                output_routing=output_routing,
                fx_bus1_send=routing_pp.get("kParamFXBus1Level")
                if isinstance(routing_pp, dict)
                else None,
                fx_bus2_send=routing_pp.get("kParamFXBus2Level")
                if isinstance(routing_pp, dict)
                else None,
            )
        )

    envelopes = []
    for i in range(4):
        pp = (data.get(f"Env{i}", {}) or {}).get("plainParams")
        envelopes.append(
            EnvelopeSpec(
                attack=_resolve(pp, "kParamAttack", schema.ENV_PARAMS),
                hold=_resolve(pp, "kParamHold", schema.ENV_PARAMS),
                decay=_resolve(pp, "kParamDecay", schema.ENV_PARAMS),
                sustain=_resolve(pp, "kParamSustain", schema.ENV_PARAMS),
                release=_resolve(pp, "kParamRelease", schema.ENV_PARAMS),
                attack_curve=_resolve(pp, "kParamCurve1", schema.ENV_PARAMS),
                decay_curve=_resolve(pp, "kParamCurve2", schema.ENV_PARAMS),
                release_curve=_resolve(pp, "kParamCurve3", schema.ENV_PARAMS),
            )
        )

    lfos = []
    for i in range(10):
        lfo_container = data.get(f"LFO{i}", {}) or {}
        pp = lfo_container.get("plainParams")
        raw_lfo_type = _resolve(pp, "kParamType", schema.LFO_PARAMS)
        raw_curve = lfo_container.get("curveData")
        curve = None
        if isinstance(raw_curve, dict) and isinstance(raw_curve.get("xVals"), list):
            # Inverse of mapping._build_lfo_curve_data -- Serum's own
            # storage is Y-axis inverted (0=top, 1=bottom), LfoCurvePointSpec
            # uses the natural convention (0=bottom, 1=top). See that
            # function's docstring / docs/PARAMETER_SCHEMA.md item 4.
            curve = [
                LfoCurvePointSpec(x=x, y=1.0 - y, tension=t)
                for x, y, t in zip(
                    raw_curve["xVals"], raw_curve["yVals"], raw_curve["curveVals"], strict=True
                )
            ]
        lfos.append(
            LfoSpec(
                curve=curve,
                rate=_resolve(pp, "kParamRate", schema.LFO_PARAMS),
                mode=_resolve(pp, "kParamMode", schema.LFO_PARAMS),
                # None when genuinely absent (Serum's real tempo-synced
                # default), not schema.LFO_PARAMS's own `default=False` --
                # matches LfoSpec.beat_sync's 3-state semantics (see its
                # docstring), fixed 2026-08-01 alongside the write-side bug.
                beat_sync=(pp.get("kParamBeatSync") if isinstance(pp, dict) else None),
                delay=_resolve(pp, "kParamDelay", schema.LFO_PARAMS),
                rise=_resolve(pp, "kParamRise", schema.LFO_PARAMS),
                smooth=_resolve(pp, "kParamSmooth", schema.LFO_PARAMS),
                shape=_REVERSE_LFO_TYPES.get(raw_lfo_type, raw_lfo_type)
                if raw_lfo_type is not None
                else None,
                mono=bool(_resolve(pp, "kParamMono", schema.LFO_PARAMS)),
                swing=_resolve(pp, "kParamSwing", schema.LFO_PARAMS),
                dotted=bool(_resolve(pp, "kParamDotted", schema.LFO_PARAMS)),
                triplets=bool(_resolve(pp, "kParamTriplets", schema.LFO_PARAMS)),
                rate10x=bool(_resolve(pp, "kParamRate10x", schema.LFO_PARAMS)),
            )
        )

    macros = []
    for i in range(8):
        container = data.get(f"Macro{i}", {}) or {}
        pp = container.get("plainParams")
        macros.append(
            MacroSpec(
                name=container.get("name", ""),
                value=_resolve(pp, "kParamValue", schema.MACRO_PARAMS),
            )
        )

    fx_chain = []
    # module_id_by_flat_index[i] = fx_chain[i]'s real destModuleID
    # (rack*100 + position-within-that-rack, see mapping._fx_dest_module_id)
    # -- needed below to match ModSlot destinations, which is NOT the same
    # as i once more than one rack is in use.
    module_id_by_flat_index: list[int] = []
    for rack in range(3):
        position_in_rack = 0
        for entry in (data.get(f"FXRack{rack}", {}) or {}).get("FX", []) or []:
            type_id = entry.get("type")
            fx_name = schema.FX_TYPE_IDS.get(type_id)
            if fx_name is None or fx_name not in entry or fx_name not in schema.FX_PARAMS:
                # fx_name is None: a genuinely unknown FX type ID (not even
                # in FX_TYPE_IDS) -- e.g. a future Serum version's new FX
                # type this project hasn't caught up on. fx_name not in
                # schema.FX_PARAMS: a KNOWN type ID with no schema entry yet
                # (see count_unmodeled_fx_units) -- as of 2026-07-30 all 16
                # known FX_TYPE_IDS are modeled (FXSplit/FXSplit3/FXSplitMS
                # included, see docs/PARAMETER_SCHEMA.md item 5), so this
                # branch is a forward-compat safety net today, not a real
                # gap. Either way: skip rather than crash. Still counts
                # towards this rack's position (Serum itself counts it), so
                # later real units' destModuleID stays correctly aligned.
                position_in_rack += 1
                continue
            pp = entry[fx_name].get("plainParams")
            if not isinstance(pp, dict):
                # Real-world finding: an FX unit's plainParams can be the raw
                # string sentinel "default" (same pattern as VoiceFilter0/1
                # when never touched, see _sub_plain_params) instead of a
                # dict -- `.get("plainParams", {}) or {}` doesn't catch this
                # since a non-empty string is truthy, and used to crash with
                # AttributeError on the next line.
                pp = {}
            # kParamWet absent means fully wet (100.0) for every FX type,
            # confirmed live 2026-07-29 -- see mapping.build_fx_unit. Each
            # FX_PARAMS type's own schema default (e.g. FXDelay's 30.0) is
            # only what's typically OBSERVED when the key is present, not
            # the true absent-state value, so it must not be used here.
            wet = pp.get("kParamWet", 100.0)
            params = {k: v for k, v in pp.items() if k != "kParamWet"}
            # Opaque passthrough, see FxUnitSpec.flex's docstring -- only
            # preserved for round-trip, semantics not interpreted here.
            flex = entry.get("flex")
            flex = flex if isinstance(flex, list) else None
            fx_chain.append(FxUnitSpec(type=fx_name, wet=wet, params=params, rack=rack, flex=flex))
            module_id_by_flat_index.append(rack * 100 + position_in_rack)
            position_in_rack += 1

    # fx{i}.wet destinations aren't in the static _REVERSE_MOD_DEST_TARGETS
    # table -- an FX rack slot's destModuleTypeString is whichever FX type
    # is actually there, only known from this preset's own fx_chain (see
    # mapping._resolve_mod_destination). Keyed by the real destModuleID
    # (module_id_by_flat_index[idx]), not the flat index idx itself, since
    # those diverge once rack 1/2 are in use -- but still NAMED "fx{idx}.wet"
    # using the flat index, matching how generation addresses fx_chain.
    fx_wet_dest_by_key = {
        (fx.type, module_id_by_flat_index[idx], "kParamWet"): f"fx{idx}.wet"
        for idx, fx in enumerate(fx_chain)
    }
    # Mirrors mapping._resolve_mod_destination's FX_EXTRA_MOD_DEST_PARAMS
    # handling on the write side -- confirmed non-wet FX params, per type.
    for idx, fx in enumerate(fx_chain):
        for suffix, (param_name, _param_id) in schema.FX_EXTRA_MOD_DEST_PARAMS.get(
            fx.type, {}
        ).items():
            fx_wet_dest_by_key[(fx.type, module_id_by_flat_index[idx], param_name)] = (
                f"fx{idx}.{suffix}"
            )

    # Only routes whose source AND destination are both in our resolved
    # vocabulary (see schema.MOD_SOURCE_IDS / MOD_DEST_TARGETS) round-trip
    # here -- everything else (undecoded sources, unmodeled destinations)
    # is silently skipped, since we can't name it safely. It still survives
    # unchanged in the raw data (mapping.apply_spec never touches ModSlot
    # keys it didn't create), it just won't show up in describe_preset or
    # be visible to the LLM when editing.
    mod_routes = []
    for key, entry in data.items():
        if not (isinstance(key, str) and key.startswith("ModSlot") and isinstance(entry, dict)):
            continue
        src = entry.get("source")
        if not (isinstance(src, list) and len(src) == 2):
            continue
        source_name = _REVERSE_MOD_SOURCE_IDS.get(src[0])
        if source_name is None:
            continue
        dest_key = (
            entry.get("destModuleTypeString"),
            entry.get("destModuleID"),
            entry.get("destModuleParamName"),
        )
        dest_name = _REVERSE_MOD_DEST_TARGETS.get(dest_key) or fx_wet_dest_by_key.get(dest_key)
        if dest_name is None:
            continue
        pp = entry.get("plainParams")
        if not isinstance(pp, dict):
            # Same "default" string sentinel pattern as the FX/VoiceFilter
            # cases above -- `.get("plainParams", {}) or {}` doesn't catch
            # it since a non-empty string is truthy (found live on a real
            # Factory preset's ModSlot, not just third-party content).
            pp = {}
        # source[1]/subIndex -- Serum's general "Aux"/"Via" second-source
        # system (see ModRouteSpec.aux_source / mapping._build_modslot_entry).
        # 0 is the "no aux" sentinel (no valid MOD_SOURCE_IDS value is 0);
        # only extracted when it resolves to a KNOWN source name, same
        # "only round-trip what we can name safely" policy as the primary
        # source/destination above.
        aux_source_name = _REVERSE_MOD_SOURCE_IDS.get(src[1]) if src[1] else None
        mod_routes.append(
            ModRouteSpec(
                source=source_name,
                destination=dest_name,
                amount=pp.get("kParamAmount", 0.0),
                bipolar=bool(pp.get("kParamBipolar", False)),
                aux_source=aux_source_name,
                aux_inverted=bool(pp.get("kParamAuxInverted", False)),
            )
        )

    global_pp = (data.get("Global0", {}) or {}).get("plainParams")
    global_spec = GlobalSpec(
        master_volume=_resolve(global_pp, "kParamMasterVolume", schema.GLOBAL_PARAMS),
        mono=bool(_resolve(global_pp, "kParamMonoToggle", schema.GLOBAL_PARAMS)),
        portamento_time=_resolve(global_pp, "kParamPortamentoTime", schema.GLOBAL_PARAMS),
        poly_count=_resolve(global_pp, "kParamPolyCount", schema.GLOBAL_PARAMS),
        limit_same_note_polyphony=bool(
            _resolve(global_pp, "kParamLimitSameNotePolyphony", schema.GLOBAL_PARAMS)
        ),
        fx_bus1_volume=global_pp.get("kParamFXBus1Vol") if isinstance(global_pp, dict) else None,
        fx_bus2_volume=global_pp.get("kParamFXBus2Vol") if isinstance(global_pp, dict) else None,
        direct_volume=global_pp.get("kParamDirectVol") if isinstance(global_pp, dict) else None,
        # Raw float ordinal (1.0/2.0), NOT the string enum RoutingSlot uses
        # for the same meaning -- see schema.GLOBAL_PARAMS['kParamFXBus1Dest'].
        fx_bus1_destination={1.0: "master", 2.0: "direct"}.get(
            global_pp.get("kParamFXBus1Dest") if isinstance(global_pp, dict) else None
        ),
        fx_bus2_destination={1.0: "master", 2.0: "direct"}.get(
            global_pp.get("kParamFXBus2Dest") if isinstance(global_pp, dict) else None
        ),
        bend_range_up=global_pp.get("kParamBendRangeUp") if isinstance(global_pp, dict) else None,
        bend_range_down=(
            global_pp.get("kParamBendRangeDn") if isinstance(global_pp, dict) else None
        ),
        legato=(
            bool(global_pp["kParamLegato"])
            if isinstance(global_pp, dict) and "kParamLegato" in global_pp
            else None
        ),
        porta_always=(
            bool(global_pp["kParamPortaAlways"])
            if isinstance(global_pp, dict) and "kParamPortaAlways" in global_pp
            else None
        ),
        porta_scaled=(
            bool(global_pp["kParamPortaScaled"])
            if isinstance(global_pp, dict) and "kParamPortaScaled" in global_pp
            else None
        ),
        portamento_curve=(
            global_pp.get("kParamPortamentoCurve") if isinstance(global_pp, dict) else None
        ),
        swing=global_pp.get("kParamSwing") if isinstance(global_pp, dict) else None,
        swing_div=global_pp.get("kParamSwingDiv") if isinstance(global_pp, dict) else None,
        transpose=global_pp.get("kParamTranspose") if isinstance(global_pp, dict) else None,
        global_tuning=global_pp.get("kParamGlobalTuning") if isinstance(global_pp, dict) else None,
        oversampling=global_pp.get("kParamOversampling") if isinstance(global_pp, dict) else None,
        s1_compatibility=(
            bool(global_pp["kParamS1Compatibility"])
            if isinstance(global_pp, dict) and "kParamS1Compatibility" in global_pp
            else None
        ),
        use_ultra_on_render=(
            bool(global_pp["kParamUseUltraOnRender"])
            if isinstance(global_pp, dict) and "kParamUseUltraOnRender" in global_pp
            else None
        ),
        voice_priority=global_pp.get("kParamVoicePriority")
        if isinstance(global_pp, dict)
        else None,
        note_latch=(
            bool(global_pp["kParamNoteLatch"])
            if isinstance(global_pp, dict) and "kParamNoteLatch" in global_pp
            else None
        ),
        voice_amp=global_pp.get("kParamVoiceAmp") if isinstance(global_pp, dict) else None,
    )

    arp_pp = (data.get("Arp0", {}) or {}).get("plainParams")
    arp_spec = None
    if isinstance(arp_pp, dict) and arp_pp.get("kParamEnabled"):
        clip_pp = (data.get("ArpClip0", {}) or {}).get("plainParams")
        raw_shape = _resolve(clip_pp, "kParamShape", schema.ARPCLIP_PARAMS)
        raw_transpose_shape = (
            clip_pp.get("kParamTransposeShape") if isinstance(clip_pp, dict) else None
        )
        pattern_notes: list[ArpPatternNoteSpec] = []
        pattern_step_beats = 0.25
        pattern_length_beats = None
        if raw_shape == "Pattern":
            clip = (data.get("ArpClip0", {}) or {}).get("clip")
            inferred = _infer_arp_pattern(clip)
            if inferred is not None:
                pattern_notes, pattern_step_beats = inferred
                # Real loop length, carried through so an edit doesn't drop
                # it (Serum loops after one bar without it).
                if isinstance(clip, dict) and clip.get("regionEndBeats"):
                    pattern_length_beats = float(clip["regionEndBeats"])
        arp_spec = ArpSpec(
            enabled=True,
            shape=_REVERSE_ARP_SHAPES.get(raw_shape, raw_shape),
            rate=_resolve(clip_pp, "kParamRate", schema.ARPCLIP_PARAMS),
            gate=_resolve(clip_pp, "kParamGate", schema.ARPCLIP_PARAMS),
            dotted=bool(_resolve(clip_pp, "kParamDotted", schema.ARPCLIP_PARAMS)),
            triplets=bool(_resolve(clip_pp, "kParamTriplets", schema.ARPCLIP_PARAMS)),
            transpose_shift=_resolve(clip_pp, "kParamTransposeShift", schema.ARPCLIP_PARAMS),
            transpose_shape=(
                _REVERSE_ARP_SHAPES.get(raw_transpose_shape, raw_transpose_shape)
                if raw_transpose_shape
                else None
            ),
            pattern=pattern_notes or None,
            pattern_step_beats=pattern_step_beats,
            pattern_length_beats=pattern_length_beats,
            chance=clip_pp.get("kParamChance") if isinstance(clip_pp, dict) else None,
            offset=clip_pp.get("kParamOffset") if isinstance(clip_pp, dict) else None,
            transpose_range=(
                clip_pp.get("kParamTransposeRange") if isinstance(clip_pp, dict) else None
            ),
            retrig_rate=clip_pp.get("kParamRetrigRate") if isinstance(clip_pp, dict) else None,
            first_note_retrig=(
                bool(clip_pp["kParamFirstNoteRetrig"])
                if isinstance(clip_pp, dict) and "kParamFirstNoteRetrig" in clip_pp
                else None
            ),
            note_retrig=(
                bool(clip_pp["kParamNoteRetrig"])
                if isinstance(clip_pp, dict) and "kParamNoteRetrig" in clip_pp
                else None
            ),
            velo_enabled=(
                bool(clip_pp["kParamVeloEnabled"])
                if isinstance(clip_pp, dict) and "kParamVeloEnabled" in clip_pp
                else None
            ),
            velo_target=clip_pp.get("kParamVeloTarget") if isinstance(clip_pp, dict) else None,
            wrap_range=clip_pp.get("kParamWrapRange") if isinstance(clip_pp, dict) else None,
            wrap_phantom_note=(
                clip_pp.get("kParamWrapPhantomNote") if isinstance(clip_pp, dict) else None
            ),
            key_zone_min=arp_pp.get("kParamKeyZoneMin") if isinstance(arp_pp, dict) else None,
            key_zone_max=arp_pp.get("kParamKeyZoneMax") if isinstance(arp_pp, dict) else None,
            midi_select_octave=(
                arp_pp.get("kParamMidiSelectOctave") if isinstance(arp_pp, dict) else None
            ),
            beat_retrig=(
                bool(clip_pp["kParamBeatRetrig"])
                if isinstance(clip_pp, dict) and "kParamBeatRetrig" in clip_pp
                else None
            ),
            launch_retrig=(
                bool(clip_pp["kParamLaunchRetrig"])
                if isinstance(clip_pp, dict) and "kParamLaunchRetrig" in clip_pp
                else None
            ),
            velo_retrig=(
                bool(clip_pp["kParamVeloRetrig"])
                if isinstance(clip_pp, dict) and "kParamVeloRetrig" in clip_pp
                else None
            ),
            velo_decay=clip_pp.get("kParamVeloDecay") if isinstance(clip_pp, dict) else None,
            repeats=clip_pp.get("kParamRepeats") if isinstance(clip_pp, dict) else None,
            transpose_step=clip_pp.get("kParamTranspose") if isinstance(clip_pp, dict) else None,
            thru=(
                bool(clip_pp["kParamThru"])
                if isinstance(clip_pp, dict) and "kParamThru" in clip_pp
                else None
            ),
            range_wrap_mode=(
                clip_pp.get("kParamRangeWrapMode") if isinstance(clip_pp, dict) else None
            ),
            playback_mode=clip_pp.get("kParamPlaybackMode") if isinstance(clip_pp, dict) else None,
            playback_mode_time=(
                clip_pp.get("kParamPlaybackModeTime") if isinstance(clip_pp, dict) else None
            ),
            step_action=clip_pp.get("kParamStepAction") if isinstance(clip_pp, dict) else None,
        )

    # VoicePanel0 -- see VoiceUnisonSpec's docstring for the full decode.
    voice_panel_pp = (data.get("VoicePanel0", {}) or {}).get("plainParams")
    voice_unison = None
    if isinstance(voice_panel_pp, dict):

        def _voice_list(suffix: str) -> list[float | None] | None:
            # Builds a dense list[0..N-1] up to the highest present voice
            # index for this family; a genuinely absent middle voice (a
            # real case found live -- kParamVoice2EnvTime absent while
            # voices 1/3+ had it) becomes None, distinct from an explicit
            # 0.0 -- see VoiceUnisonSpec's docstring.
            keys = [f"kParamVoice{i}{suffix}" for i in range(1, 9)]
            if not any(k in voice_panel_pp for k in keys):
                return None
            last_present = max(i for i, k in enumerate(keys) if k in voice_panel_pp)
            return [voice_panel_pp.get(k) for k in keys[: last_present + 1]]

        pan = _voice_list("Pan")
        detune = _voice_list("Detune")
        filter_cutoff = _voice_list("FilterCutoff")
        env_time = _voice_list("EnvTime")
        mod1 = _voice_list("Mod1")
        mod2 = _voice_list("Mod2")
        scalar_fields = {
            "random_pan": voice_panel_pp.get("kParamGlobalRandomOscPan"),
            "random_detune": voice_panel_pp.get("kParamGlobalRandomOscDetune"),
            "random_detune_10x": (
                bool(voice_panel_pp["kParamGlobalRandomOscDetune10x"])
                if "kParamGlobalRandomOscDetune10x" in voice_panel_pp
                else None
            ),
            "random_env_time": voice_panel_pp.get("kParamGlobalRandomEnvTime"),
            "random_filter_cutoff": voice_panel_pp.get("kParamGlobalRandomFilterCutoff"),
            "scaling_env_time": voice_panel_pp.get("kParamGlobalScalingEnvTime"),
            "scaling_lfo_time": voice_panel_pp.get("kParamGlobalScalingLfoTime"),
            "scaling_lfo_time_snap": (
                bool(voice_panel_pp["kParamGlobalScalingLfoTimeSnap"])
                if "kParamGlobalScalingLfoTimeSnap" in voice_panel_pp
                else None
            ),
            "affects_osc_a": (
                bool(voice_panel_pp["kParamOscA"]) if "kParamOscA" in voice_panel_pp else None
            ),
            "affects_osc_b": (
                bool(voice_panel_pp["kParamOscB"]) if "kParamOscB" in voice_panel_pp else None
            ),
            "affects_osc_c": (
                bool(voice_panel_pp["kParamOscC"]) if "kParamOscC" in voice_panel_pp else None
            ),
            "affects_osc_noise": (
                bool(voice_panel_pp["kParamOscN"]) if "kParamOscN" in voice_panel_pp else None
            ),
            "affects_osc_sub": (
                bool(voice_panel_pp["kParamOscS"]) if "kParamOscS" in voice_panel_pp else None
            ),
            "voice_count": voice_panel_pp.get("kParamVoiceCount"),
        }
        if any(
            v is not None
            for v in (pan, detune, filter_cutoff, env_time, mod1, mod2, *scalar_fields.values())
        ):
            voice_unison = VoiceUnisonSpec(
                pan=pan,
                detune=detune,
                filter_cutoff=filter_cutoff,
                env_time=env_time,
                mod1=mod1,
                mod2=mod2,
                **scalar_fields,
            )

    return PresetSpec(
        name="",
        description="",
        oscillators=oscillators,
        filters=filters,
        envelopes=envelopes,
        lfos=lfos,
        macros=macros,
        fx_chain=fx_chain,
        mod_routes=mod_routes,
        arp=arp_spec,
        voice_unison=voice_unison,
        **{"global": global_spec},
    )
