"""GivEnergy Tariff Optimiser Daemon (Main Entrypoint).

Orchestrates daily planning runs, battery state monitoring, end-of-day financial audits,
and GivTCP slot programming by composing modular domain services.
Re-exports domain functions to preserve single facade interface across test suites.
"""

import os
import sys
import math
import asyncio
import logging
from datetime import datetime, timezone

# Single source of truth for the add-on version
from version import __version__

# Import custom configurations
try:
    import config
except ImportError:
    print("Error: config.py not found. Please ensure config.py is in the same directory.")
    sys.exit(1)

# Import domain contracts
from contracts import (
    InverterTelemetry,
    OctopusRateSlot,
    GivTCPWriteSlot,
    LLMVetoDecision,
)

# Re-export state persistence functions
from state import (
    setup_logging,
    load_state,
    save_state,
    load_daily_stats,
    save_daily_stats,
    init_daily_stats,
    update_daily_stats,
    archive_daily_stats_history,
    _record_plan,
    _last_plan,
)

# Re-export Octoplus flexibility session helpers
from octoplus import (
    get_octoplus_entity_name,
    parse_octoplus_session,
    obtain_kraken_token,
    fetch_live_octoplus_sessions,
    is_power_down_slot_dt,
    is_power_up_slot_dt,
    clear_octoplus_cache,
)

# Re-export rewards helpers (Wheel of Fortune & Monday scratchcard)
from rewards import (
    is_wheel_spins_enabled,
    is_scratchcard_alerts_enabled,
    auto_spin_available_wheels,
    check_octoplus_scratchcard_status,
)

# Re-export Axle Energy Self-Dispatch VPP helpers (ADR 0015)
from axle import (
    get_axle_token,
    is_axle_enabled,
    test_axle_connection,
    fetch_axle_event,
    parse_axle_payload,
    is_axle_event_active,
    is_axle_precharge_window,
    clear_axle_cache,
)

# Re-export simulation engine math
from simulation import (
    run_optimization,
    run_light_monitor,
    check_axle_events,
    check_octoplus_events,
)

# Re-export appliance telemetry & washing machine dashboard operations
from appliance import (
    get_washing_machine_telemetry,
    detect_wash_cycle_state,
    calculate_cycle_cost,
    recommend_cheap_wash_slots,
    update_washing_machine_stats,
    generate_appliance_dashboard_summary,
)

# Re-export tariff API operations
from tariffs import (
    parse_utc_iso,
    fetch_export_rate,
    fetch_agile_rates,
    discover_account_tariffs,
    extract_product_code_from_tariff,
    is_auto_detect_enabled,
    _export_rate_cache,
    _account_tariffs_cache,
)

# Re-export solar API operations
from solar import (
    fetch_solar_forecast,
    get_solar_kwh_for_slot,
    fetch_parallel_solar_forecasts,
)

# Re-export profile helpers
from profiler import (
    get_load_kwh_for_slot,
    is_power_down_slot,
)

# Re-export GivTCP REST & Modbus operations
from givtcp import (
    find_key_recursive,
    read_inverter_charge_slots,
    get_inverter_telemetry,
    get_inverter_soc,
    get_inverter_capabilities,
    get_effective_export_rate_w,
    set_inverter_charge_slots,
    set_inverter_discharge_slot,
    trigger_force_export,
    HAS_MODBUS,
)

# Re-export LLM ChatGPT veto operations
from llm import (
    test_openai_connection,
    get_openai_model,
    chatgpt_veto_plan,
    chatgpt_select_candidate,
    generate_daily_summary,
)

# Initialize logging system
setup_logging()


# ── End-of-day audit: summarise the day using persisted state + daily stats ──
async def run_end_of_day_audit():
    """Run midnight audit summarizing daily performance & financial savings via ChatGPT."""
    logging.info("========================================")
    logging.info("     END-OF-DAY AUDIT")
    logging.info("========================================")

    state = load_state()
    stats = load_daily_stats()
    now_local = datetime.now().astimezone()
    today = now_local.date().isoformat()
    now_iso = now_local.isoformat()

    if stats.get('date') != today:
        logging.info(f"No stats accumulated for today ({today}); daily stats file has date={stats.get('date')}")

    last_plan = state.get('last_plan')
    if last_plan:
        logging.info(f"Today's plan (generated at {state.get('last_plan_at', 'unknown')}):")
        for k, v in last_plan.items():
            logging.info(f"  {k}: {v}")
    else:
        logging.info("No plan on record for today.")

    summary_stats = dict(stats) if stats.get('date') == today else {
        'date': today,
        'start_soc': (last_plan or {}).get('current_soc', '?'),
        'end_soc': '?',
        'runs': 1 if last_plan else 0,
        'charge_windows': [last_plan['charge_window']] if last_plan and last_plan.get('charge_window') else [],
        'total_charged_kwh': (last_plan or {}).get('charge_window', {}).get('kwh', 0) if last_plan else 0,
        'negative_rate_kwh': 0,
        'solar_kwh_forecast': (last_plan or {}).get('solar_forecast_kwh', 0),
        'iboost_kwh_forecast': 0,
        'min_rate_seen': (last_plan or {}).get('min_rate', 0),
        'max_rate_seen': (last_plan or {}).get('max_rate', 0),
        'no_charge_runs': 0,
    }

    try:
        live_soc = await get_inverter_soc()
        if live_soc is not None:
            summary_stats['end_soc'] = live_soc
    except Exception:
        pass

    summary_stats['timestamp'] = now_iso
    summary_stats['audited_at'] = now_iso

    chatgpt_summary = None
    if summary_stats.get('date') == today or last_plan:
        chatgpt_summary = generate_daily_summary(summary_stats)
        if chatgpt_summary:
            summary_stats['chatgpt_summary'] = chatgpt_summary

    save_daily_stats(summary_stats)
    logging.info("========================================")
    return summary_stats


def record_startup_version(current_version, load_state_fn=load_state, save_state_fn=save_state):
    """Compare current_version against persisted last_version in state.json and log upgrades.

    Returns (status, previous_version) where status is 'upgraded', 'initialized', or 'unchanged'.
    """
    try:
        st = load_state_fn()
        if not isinstance(st, dict):
            st = {}
    except Exception:
        st = {}
    prev_version = st.get('last_version')
    if prev_version == current_version:
        return "unchanged", prev_version
    if prev_version:
        logging.info(f"🚀 [UPDATE APPLIED] GivEnergy Tariff Optimiser upgraded: v{prev_version} → v{current_version}")
        status = "upgraded"
    else:
        logging.info(f"ℹ️ [VERSION TRACKING] Initialized version baseline: v{current_version}")
        status = "initialized"
    st['last_version'] = current_version
    st['last_updated_at'] = datetime.now(timezone.utc).isoformat()
    try:
        save_state_fn(st)
    except Exception:
        pass
    return status, prev_version


def compute_aligned_sleep_seconds(interval_minutes, now_utc=None):
    """Compute seconds until the next wall-clock boundary for interval_minutes.

    Prevents cumulative clock drift across 30-minute cycles (e.g. wakes on :00/:30
    so scheduled 17:00 daily plans fire punctually instead of drifting to 17:10).
    """
    interval_sec = max(60, int(interval_minutes) * 60)
    now = now_utc or datetime.now(timezone.utc)
    secs_into_day = now.hour * 3600 + now.minute * 60 + now.second
    remainder = secs_into_day % interval_sec
    wait_sec = interval_sec - remainder
    if wait_sec < 15:
        wait_sec += interval_sec
    return int(wait_sec)


def compute_next_sleep_slice(sub_interval_sec, remaining_sec, axle_event=None, now_utc=None):
    """Compute the next sleep duration in seconds.

    Normally returns min(sub_interval_sec, remaining_sec). When an upcoming Axle VPP export
    starts within the next slice, shortens the sleep to wake up right at T=0 so /forceExport
    fires on the exact start second (capturing all 60/60 minutes of £1.00/kWh export).
    """
    base_slice = max(1, min(int(sub_interval_sec), int(remaining_sec)))
    if axle_event and axle_event.get('start') and axle_event.get('import_export', 'export') == 'export':
        now = now_utc or datetime.now(timezone.utc)
        secs_to_start = (axle_event['start'] - now).total_seconds()
        if 0 < secs_to_start < base_slice:
            return max(1, int(math.ceil(secs_to_start)))
    return base_slice


# ── Main Daemon Loop ─────────────────────────────────────────────────────────
async def main():
    """Daemon execution loop managing daily plan triggers, drift checks, and sleep intervals."""
    run_once = os.environ.get('RUN_ONCE', 'false').lower() in ('true', '1', 'yes')
    interval = int(os.environ.get('INTERVAL_MINUTES', 30))
    debug_enabled = os.environ.get('DEBUG_LOGGING', 'false').lower() in ('true', '1', 'yes')

    # Configure logging level & silence third-party HTTP debug logs when debug_logging is false
    if debug_enabled:
        logging.getLogger().setLevel(logging.DEBUG)
        logging.info("🔊 DEBUG LOGGING IS ENABLED (verbose HTTP and socket traces ON).")
    else:
        logging.getLogger().setLevel(logging.INFO)
        for _logger_name in (
            "urllib3", "httpx", "httpx2", "httpcore", "httpcore2",
            "openai", "openai._base_client", "requests"
        ):
            logging.getLogger(_logger_name).setLevel(logging.WARNING)

    # Startup checks: validate version sync
    try:
        with open(os.path.join(os.path.dirname(__file__), 'config.yaml')) as _f:
            for _line in _f:
                if _line.strip().startswith('version:'):
                    _yaml_ver = _line.split(':', 1)[1].strip().strip('"').strip("'")
                    if _yaml_ver != __version__:
                        logging.warning(
                            f"VERSION MISMATCH: config.yaml says '{_yaml_ver}' "
                            f"but code says '{__version__}'. Fix before releasing."
                        )
                    break
    except FileNotFoundError:
        pass  # container may not have config.yaml at runtime path

    logging.info("========================================")
    logging.info(f"  GivEnergy Tariff Optimiser v{__version__}")
    logging.info("========================================")
    record_startup_version(__version__)

    # Auto-detect GivEnergy inverter hardware specs from GivTCP (/getCache)
    inv_caps = get_inverter_capabilities(use_cache=False)
    if inv_caps:
        inv_type = inv_caps.get("inverter_type", "Unknown")
        hw_bat_rate = inv_caps.get("max_battery_rate_w")
        hw_inv_rate = inv_caps.get("max_inverter_rate_w")
        hw_cap_kwh = inv_caps.get("battery_capacity_kwh")
        logging.info(
            f"✓ [GIVTCP AUTO-DETECT] Inverter: {inv_type} | "
            f"Max Battery Rate: {hw_bat_rate or '?'}W | "
            f"Max AC Rate: {hw_inv_rate or '?'}W | "
            f"Capacity: {hw_cap_kwh or '?'} kWh"
        )
        if hw_bat_rate and hw_bat_rate > 0:
            config.MAX_BATTERY_CHARGE_RATE = hw_bat_rate
        if hw_cap_kwh and hw_cap_kwh > 0:
            config.BATTERY_CAPACITY_KWH = hw_cap_kwh

    logging.info("--- Effective config (config.py) ---")
    logging.info(f"  BASE_LOAD_W            = {getattr(config, 'BASE_LOAD_W', 400)} W")
    logging.info(f"  BATTERY_CAPACITY_KWH   = {getattr(config, 'BATTERY_CAPACITY_KWH', 9.5)} kWh")
    logging.info(f"  MAX_BATTERY_CHARGE_RATE= {getattr(config, 'MAX_BATTERY_CHARGE_RATE', 3000)} W")
    logging.info(f"  IBOOST_MAX_DIVERT_RATE = {getattr(config, 'IBOOST_MAX_DIVERT_RATE', 3000)} W")
    logging.info(f"  SOLAR_KWP              = {getattr(config, 'SOLAR_KWP', 10.0)} kWp")
    logging.info(f"  IMPORT_TARIFF          = {getattr(config, 'AGILE_TARIFF_CODE', '?')}")
    logging.info(f"  EXPORT_TARIFF          = {getattr(config, 'EXPORT_TARIFF_CODE', '?')}")
    live_export = fetch_export_rate()
    fallback_export = getattr(config, 'EXPORT_RATE_P_FALLBACK', 12.0)
    logging.info(f"  EXPORT_RATE (live)     = {live_export:.2f}p/kWh  (fallback: {fallback_export:.2f}p)")
    logging.info(f"  ARBITRAGE_MARGIN_P     = {getattr(config, 'ARBITRAGE_MARGIN_P', 1.5)}p")
    logging.info(f"  ROUND_TRIP_EFFICIENCY  = {getattr(config, 'BATTERY_ROUND_TRIP_EFFICIENCY', 0.92)}")
    logging.info(f"  GIVTCP_URL             = {getattr(config, 'GIVTCP_URL', None) or 'not set (Modbus fallback)'}")
    logging.info(f"  INTERVAL_MINUTES       = {interval}")
    logging.info(f"  RUN_ONCE               = {run_once}")
    logging.info(f"  AXLE_DISPATCH          = {'ENABLED' if is_axle_enabled() else 'DISABLED'}")
    logging.info("------------------------------------")
    test_openai_connection()
    if is_axle_enabled():
        tok = get_axle_token()
        success, msg, event_data = test_axle_connection(tok)
        if success:
            export_w = get_effective_export_rate_w()
            logging.info(f"✓ Axle Energy API connected successfully — Self-Dispatch VPP ENABLED (Export limit: {export_w}W).")
            if event_data and event_data.get('start_time'):
                logging.info(f"  Axle: Scheduled event: {event_data.get('start_time')} to {event_data.get('end_time')} ({event_data.get('import_export', 'export')})")
            else:
                logging.info("  Axle: No upcoming events currently scheduled.")
        else:
            logging.warning(f"✗ Axle Energy API: {msg}")
    else:
        logging.info("ℹ Axle Energy VPP Self-Dispatch is DISABLED (enable via Configuration tab toggle or set ENABLE_AXLE_DISPATCH=True).")
    logging.info("========================================")

    plan_hour = int(os.environ.get('DAILY_PLAN_HOUR', '17'))
    audit_hour = int(os.environ.get('DAILY_AUDIT_HOUR', '23'))
    is_startup = True
    skip_next_light_monitor = False
    logging.info(f"Scheduling: daily plan at {plan_hour:02d}:00, audit at {audit_hour:02d}:00 (local time).")

    while True:
        try:
            state = load_state()
            now_local = datetime.now().astimezone()
            today_str = now_local.date().isoformat()

            # 1. End-of-day audit — once per day at/after audit_hour
            if now_local.hour >= audit_hour and state.get('last_audit_date') != today_str:
                try:
                    summary_stats = await run_end_of_day_audit()
                    state['last_audit_date'] = today_str
                    save_state(state)
                    daily_stats = summary_stats or load_daily_stats()
                    archive_daily_stats_history(daily_stats)
                except Exception as e:
                    logging.error(f"Audit failed: {e}", exc_info=True)

            # 2. Daily plan — fire if startup, OR scheduled 17:00 daily run, OR calendar day changed.
            last_plan_date = state.get('last_plan_date')
            last_daily_plan_date = state.get('last_daily_plan_date')
            need_first_plan = last_plan_date is None
            need_new_day_plan = (last_plan_date != today_str)
            need_scheduled_plan = (now_local.hour >= plan_hour and last_daily_plan_date != today_str)

            if is_startup or need_first_plan or need_new_day_plan or need_scheduled_plan:
                if run_once:
                    logging.info("===== PLANNING RUN (RUN_ONCE) =====")
                else:
                    if is_startup:
                        reason = "add-on startup"
                    elif need_first_plan:
                        reason = "first plan since startup"
                    elif need_scheduled_plan:
                        reason = f"scheduled at {plan_hour:02d}:00"
                    else:
                        reason = "new calendar day detected"
                    logging.info(f"===== DAILY PLANNING RUN ({reason}) =====")
                _last_plan.clear()
                await run_optimization()
                if _last_plan:
                    state = load_state()  # reload in case audit modified it
                    state['last_plan'] = dict(_last_plan)
                    state['last_plan_at'] = _last_plan.get('at')
                    state['last_plan_date'] = today_str
                    if now_local.hour >= plan_hour:
                        state['last_daily_plan_date'] = today_str
                    save_state(state)

                # Check Octoplus Wheel of Fortune spins & Monday scratchcard
                try:
                    if is_wheel_spins_enabled():
                        spin_res = auto_spin_available_wheels()
                        if spin_res.get('spins_executed', 0) > 0:
                            logging.info(f"🎡 [OCTOPUS REWARDS] Auto-spin executed: {spin_res.get('spins_executed')} spin(s). Prizes: {spin_res.get('prizes')}")
                    if is_scratchcard_alerts_enabled():
                        scratch_res = check_octoplus_scratchcard_status()
                        if scratch_res.get('available'):
                            logging.info("🎟️ [OCTOPUS REWARDS] Monday scratchcard is available!")
                except Exception as _e_octo:
                    logging.debug(f"Octopus rewards wheel/scratchcard check notice: {_e_octo}")

                is_startup = False
            elif skip_next_light_monitor:
                skip_next_light_monitor = False
            else:
                replan_needed = await run_light_monitor()
                if replan_needed:
                    logging.info("===== RE-PLANNING RUN (triggered by SoC drift) =====")
                    _last_plan.clear()
                    await run_optimization()
                    if _last_plan:
                        state = load_state()
                        state['last_plan'] = dict(_last_plan)
                        state['last_plan_at'] = _last_plan.get('at')
                        state['last_plan_date'] = today_str
                        save_state(state)

        except Exception as e:
            logging.error(f"Unhandled exception in main loop: {e}", exc_info=True)

        if run_once:
            logging.info("RUN_ONCE is enabled. Exiting.")
            break

        total_sleep_sec = compute_aligned_sleep_seconds(interval)
        sub_interval_sec = int(os.environ.get('AXLE_POLL_INTERVAL_SECONDS', getattr(config, 'AXLE_POLL_INTERVAL_SECONDS', 300) if config else 300))
        elapsed_sec = 0

        poll_desc = f" (monitoring Axle & Octoplus every {sub_interval_sec // 60}m)"
        logging.info(f"Sleeping for {total_sleep_sec // 60}m {total_sleep_sec % 60}s until next :{interval:02d} boundary{poll_desc}...")

        while elapsed_sec < total_sleep_sec:
            upcoming_axle = None
            if is_axle_enabled():
                try:
                    upcoming_axle = fetch_axle_event()
                except Exception:
                    upcoming_axle = None
            slice_sec = compute_next_sleep_slice(
                sub_interval_sec, total_sleep_sec - elapsed_sec, upcoming_axle
            )
            await asyncio.sleep(slice_sec)
            elapsed_sec += slice_sec

            # Fast intraday check for flexibility events (Axle Energy VPP & Octopus Octoplus)
            if elapsed_sec < total_sleep_sec:
                try:
                    replan_needed = False
                    replan_source = ""
                    if is_axle_enabled() and await check_axle_events():
                        replan_needed = True
                        replan_source = "Axle Energy VPP event"
                    elif await check_octoplus_events():
                        replan_needed = True
                        replan_source = "Octopus Octoplus event"

                    if replan_needed:
                        logging.info(f"===== RE-PLANNING RUN (triggered by {replan_source}) =====")
                        _last_plan.clear()
                        await run_optimization()
                        if _last_plan:
                            state = load_state()
                            state['last_plan'] = dict(_last_plan)
                            state['last_plan_at'] = _last_plan.get('at')
                            state['last_plan_date'] = today_str
                            save_state(state)
                        # Re-sync loop: break sleep early and skip redundant same-tick light monitor
                        skip_next_light_monitor = True
                        break
                except Exception as _e_flex:
                    logging.warning(f"Flexibility intraday monitor error: {_e_flex}")

if __name__ == "__main__":
    asyncio.run(main())
