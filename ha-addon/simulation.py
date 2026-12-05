"""24-Hour Battery & Solar Simulation Engine.

Simulates 24-hour battery SoC evolution (48 x 30-min slots), evaluates excess solar,
load profile forecasts, iBoost hot water diversion, export pricing, and calculates
optimal grid charge windows and arbitrage opportunities.
"""

import os
import sys
import math
import logging
from datetime import datetime, timezone, timedelta

try:
    import config
except ImportError:
    config = None

import state
from version import __version__

AXLE_EXPORT_ARM_LEAD_MINUTES = 10  # Arm Timed Export only within 10m of Axle start so Eco mode covers peak & Power Down
FLEX_EVENT_NOTIFY_LEAD_MINUTES = 20  # Send HA/mobile heads-up ~15-20m before Axle VPP or Power Down starts

_AXLE_STATE_KEYS = (
    'active_axle_event_end',
    'tracked_axle_event_start',
    'axle_precharge_triggered',
    'axle_pre_alert_sent',
    'axle_export_armed',
    'axle_force_export_triggered',
)


def _clear_axle_state(cur_state):
    """Remove all Axle VPP event tracking keys from a state dict in-place."""
    for key in _AXLE_STATE_KEYS:
        cur_state.pop(key, None)
import tariffs
import solar
import profiler
import givtcp
import llm
import octoplus
import axle
import planner
import rewards


def _op():
    """Dynamically resolve functions from optimiser module if patched by tests, otherwise default to domain modules."""
    opt_mod = sys.modules.get('optimiser')
    return opt_mod if opt_mod else sys.modules[__name__]


async def check_axle_events(realtime_soc=None):
    """Poll Axle Energy API for new events, pre-charge windows, cancellations, or conclusions.
    Returns True if an event change requires an immediate full re-plan.
    """
    opt = _op()
    is_axle_fn = getattr(opt, 'is_axle_enabled', axle.is_axle_enabled)
    if not is_axle_fn():
        return False

    load_state_fn = getattr(opt, 'load_state', state.load_state)
    save_state_fn = getattr(opt, 'save_state', state.save_state)
    fetch_axle_fn = getattr(opt, 'fetch_axle_event', axle.fetch_axle_event)
    set_discharge_fn = getattr(opt, 'set_inverter_discharge_slot', givtcp.set_inverter_discharge_slot)
    force_export_fn = getattr(opt, 'trigger_force_export', givtcp.trigger_force_export)
    parse_iso_fn = getattr(opt, 'parse_utc_iso', tariffs.parse_utc_iso)

    cur_state = load_state_fn()
    now_utc = datetime.now(timezone.utc)
    axle_event = fetch_axle_fn()

    last_axle_end_str = cur_state.get('active_axle_event_end')
    tracked_axle_start_str = cur_state.get('tracked_axle_event_start')

    if axle_event and axle_event.get('start') and axle_event.get('end'):
        a_start_iso = axle_event['start'].isoformat()
        a_end_iso = axle_event['end'].isoformat()
        a_start_str = axle_event['start'].astimezone().strftime('%m-%d %H:%M')
        a_end_str = axle_event['end'].astimezone().strftime('%H:%M')
        direction = axle_event.get('import_export', 'export')

        # Case 1: Newly announced or updated Axle event within next 24h
        if axle_event['end'] > now_utc and axle_event['start'] < now_utc + timedelta(hours=24):
            # Send ~15-20 min heads-up alert before Axle VPP export (highest-value event: £1.00/kWh)
            if direction == 'export':
                secs_to_start = (axle_event['start'] - now_utc).total_seconds()
                if 0 < secs_to_start <= FLEX_EVENT_NOTIFY_LEAD_MINUTES * 60 and cur_state.get('axle_pre_alert_sent') != a_start_iso:
                    mins_left = max(1, int(round(secs_to_start / 60.0)))
                    rate_w = givtcp.get_effective_export_rate_w()
                    a_start_hm = axle_event['start'].astimezone().strftime('%H:%M')
                    a_end_hm = axle_event['end'].astimezone().strftime('%H:%M')
                    notify_fn = getattr(opt, 'send_ha_notification', rewards.send_ha_notification)
                    title = f"⚡ Axle VPP Export Starts Soon ({a_start_hm}–{a_end_hm})"
                    msg = (
                        f"High-value Axle VPP export (£1.00/kWh) starts in ~{mins_left} min at {a_start_hm}. "
                        f"Pause heavy appliances (oven, tumble dryer, washer, kettle) so your full "
                        f"{rate_w / 1000.0:.1f} kW battery discharge exports to the grid for maximum payout!"
                    )
                    logging.info(f"🔔 [AXLE ALERT] Sending {mins_left}m pre-event notification ({a_start_hm}–{a_end_hm}).")
                    notify_fn(title, msg, notification_id=f"axle_pre_{a_start_iso}", also_mobile=True)
                    cur_state['axle_pre_alert_sent'] = a_start_iso
                    save_state_fn(cur_state)

            if tracked_axle_start_str != a_start_iso or last_axle_end_str != a_end_iso:
                logging.info(
                    f"⚡ [AXLE MONITOR] New or updated Axle flexibility event detected: "
                    f"{a_start_str} - {a_end_str} ({direction.upper()}). Triggering immediate re-planning!"
                )
                cur_state['tracked_axle_event_start'] = a_start_iso
                cur_state['active_axle_event_end'] = a_end_iso
                save_state_fn(cur_state)
                return True

            # Case 2: Entering pre-charge window (e.g. 2 hours before event)
            is_precharge_fn = getattr(opt, 'is_axle_precharge_window', axle.is_axle_precharge_window)
            if is_precharge_fn(axle_event, now_utc):
                if cur_state.get('axle_precharge_triggered') != a_start_iso:
                    soc = realtime_soc
                    if soc is None:
                        get_soc_fn = getattr(opt, 'get_inverter_soc', givtcp.get_inverter_soc)
                        try:
                            soc = await get_soc_fn()
                        except Exception:
                            soc = None
                    if soc is None or soc < 98:
                        logging.info(
                            f"⚡ [AXLE MONITOR] Entering Axle pre-charge window (starts {a_start_str}). "
                            f"Current SoC is {soc if soc is not None else '?'}%. Triggering re-planning for 100% pre-charge!"
                        )
                        cur_state['axle_precharge_triggered'] = a_start_iso
                        save_state_fn(cur_state)
                        return True

            # Case 2b: Entering Just-In-Time export arming window (within 10 mins of Axle start)
            if direction == 'export':
                arm_at = axle_event['start'] - timedelta(minutes=AXLE_EXPORT_ARM_LEAD_MINUTES)
                if arm_at <= now_utc < axle_event['end']:
                    rate_w = givtcp.get_effective_export_rate_w()
                    if cur_state.get('axle_export_armed') != a_start_iso:
                        a_start_local = axle_event['start'].astimezone()
                        a_end_local = axle_event['end'].astimezone()
                        reserve_floor = int(getattr(config, 'BATTERY_RESERVE_PERCENT', 10) if config else 10)
                        logging.info(
                            f"⚡ [AXLE MONITOR] Entering export arming window ({a_start_str} - {a_end_str}) — "
                            f"arming Timed Export mode now!"
                        )
                        await set_discharge_fn(
                            a_start_local, a_end_local,
                            discharge_target=reserve_floor,
                            discharge_rate_w=rate_w,
                        )
                        cur_state['axle_export_armed'] = a_start_iso
                        save_state_fn(cur_state)

                    # Case 2c: Axle export event is LIVE — trigger GivTCP /forceExport to guarantee full-rate grid export
                    if now_utc >= axle_event['start'] and cur_state.get('axle_force_export_triggered') != a_start_iso:
                        rem_mins = max(1, int((axle_event['end'] - now_utc).total_seconds() // 60))
                        logging.info(
                            f"⚡ [AXLE MONITOR] Export event is LIVE ({a_start_str} - {a_end_str}) — "
                            f"triggering Force Export for {rem_mins}m at {rate_w}W!"
                        )
                        await force_export_fn(rem_mins, discharge_rate_w=rate_w)
                        cur_state['axle_force_export_triggered'] = a_start_iso
                        save_state_fn(cur_state)

    # Case 3: Cancelled Axle event while an active event end was tracked
    if last_axle_end_str and not axle_event:
        last_axle_end = parse_iso_fn(last_axle_end_str)
        if now_utc < last_axle_end:
            logging.info("Axle VPP Export Event cancelled by Axle — resetting inverter to Eco mode.")
            await set_discharge_fn(None, None)
            _clear_axle_state(cur_state)
            save_state_fn(cur_state)
            return True

    # Case 4: Concluded active event
    if last_axle_end_str:
        last_axle_end = parse_iso_fn(last_axle_end_str)
        if now_utc >= last_axle_end:
            logging.info("Axle VPP Export Event concluded — resetting inverter to Eco mode.")
            await set_discharge_fn(None, None)
            _clear_axle_state(cur_state)
            save_state_fn(cur_state)

    return False


async def check_octoplus_events():
    """Poll Octopus Energy Octoplus for new Power Down (Saving Sessions) or confirmed Power Up events.
    Automatically enrolls in unjoined Power Down sessions via Kraken GraphQL or Home Assistant.
    Returns True if a new or updated session requires an immediate full re-plan.
    """
    opt = _op()
    fetch_octo_fn = getattr(opt, 'fetch_live_octoplus_sessions', octoplus.fetch_live_octoplus_sessions)
    clear_cache_fn = getattr(opt, 'clear_octoplus_cache', octoplus.clear_octoplus_cache)
    load_state_fn = getattr(opt, 'load_state', state.load_state)
    save_state_fn = getattr(opt, 'save_state', state.save_state)

    cur_state = load_state_fn()
    now_utc = datetime.now(timezone.utc)

    # Force a fresh fetch from Octopus GraphQL / HA entities
    clear_cache_fn()
    try:
        sessions = fetch_octo_fn()
    except Exception as e:
        logging.warning(f"Octoplus fast monitor fetch failed: {e}")
        return False

    if not sessions:
        return False

    tracked_power_down = list(cur_state.get('tracked_power_down_events', []))
    tracked_power_up = list(cur_state.get('tracked_power_up_events', []))
    notified_power_down = list(cur_state.get('notified_power_down_events', []))
    notify_fn = getattr(opt, 'send_ha_notification', rewards.send_ha_notification)
    new_event_detected = False
    state_dirty = False

    for s in sessions:
        if s.get('start') and s.get('end') and s['end'] > now_utc and s['start'] < now_utc + timedelta(hours=24):
            stype = s.get('session_type')
            code = str(s.get('code') or s.get('event_id') or '')
            s_start_iso = s['start'].isoformat()
            s_str = s['start'].astimezone().strftime('%m-%d %H:%M')
            s_hm = s['start'].astimezone().strftime('%H:%M')
            e_str = s['end'].astimezone().strftime('%H:%M')
            event_key = f"{stype}_{code}_{s_start_iso}"

            if stype == 'power_down':
                if event_key not in tracked_power_down:
                    logging.info(
                        f"⚡ [OCTOPLUS FAST MONITOR] New Power Down session detected: {code} "
                        f"({s_str} - {e_str})! Triggering immediate re-planning to enforce zero grid import!"
                    )
                    tracked_power_down.append(event_key)
                    new_event_detected = True

                secs_to_start = (s['start'] - now_utc).total_seconds()
                if 0 < secs_to_start <= FLEX_EVENT_NOTIFY_LEAD_MINUTES * 60 and event_key not in notified_power_down:
                    mins_left = max(1, int(round(secs_to_start / 60.0)))
                    pts = s.get('reward_points', 0)
                    pts_note = f", {pts} OctoPoints/kWh" if pts else ""
                    title = f"🐙 Octopus Power Down Starts Soon ({s_hm}–{e_str})"
                    msg = (
                        f"Octopus Power Down ({code}{pts_note}) starts in ~{mins_left} min at {s_hm}. "
                        f"Pause heavy appliances (oven, tumble dryer, washer) to keep grid import at 0.0 kWh "
                        f"and earn maximum OctoPoints & Happy Hour tokens!"
                    )
                    logging.info(f"🔔 [OCTOPLUS ALERT] Sending {mins_left}m pre-event Power Down notification ({s_hm}–{e_str}).")
                    notify_fn(title, msg, notification_id=f"octoplus_pd_{code}_{s_start_iso}", also_mobile=True)
                    notified_power_down.append(event_key)
                    state_dirty = True

            elif stype == 'power_up':
                # Trigger re-plan for booked Happy Hours (is_joined=True) AND automatic non-registration Power Ups (is_joined=None).
                # Skip only explicitly unbooked promotional slots (is_joined=False).
                if s.get('is_joined') is not False and event_key not in tracked_power_up:
                    logging.info(
                        f"⚡ [OCTOPLUS FAST MONITOR] Confirmed Power Up session detected: {code} "
                        f"({s_str} - {e_str})! Triggering immediate re-planning to schedule 100% pre-charge at 0.0p/kWh!"
                    )
                    tracked_power_up.append(event_key)
                    new_event_detected = True

    if new_event_detected or state_dirty:
        cur_state['tracked_power_down_events'] = tracked_power_down
        cur_state['tracked_power_up_events'] = tracked_power_up
        cur_state['notified_power_down_events'] = notified_power_down[-20:]
        save_state_fn(cur_state)
        return new_event_detected

    return False


async def run_light_monitor():
    """Light monitor tick: check battery SoC, record load telemetry, and test for plan drift."""
    logging.info("--- Light monitor tick ---")
    try:
        opt = _op()
        get_telemetry_fn = getattr(opt, 'get_inverter_telemetry', givtcp.get_inverter_telemetry)
        get_soc_fn = getattr(opt, 'get_inverter_soc', givtcp.get_inverter_soc)
        load_state_fn = getattr(opt, 'load_state', state.load_state)
        save_state_fn = getattr(opt, 'save_state', state.save_state)

        telemetry = await get_telemetry_fn()
        realtime_soc = None
        if telemetry and 'soc' in telemetry:
            realtime_soc = telemetry['soc']
            if 'load_power' in telemetry and telemetry['load_power'] is not None:
                cur_state = load_state_fn()
                now_local = datetime.now().astimezone()
                slot_key = now_local.strftime("%H:%M")
                day_type = "weekday" if now_local.weekday() < 5 else "weekend"
                part_key = f"{day_type}_{slot_key}"
                slot_kwh = (telemetry['load_power'] / 1000.0) * 0.5
                history_dict = cur_state.setdefault('load_profile_history', {})
                
                # Update partitioned history (retains 14 weekday/weekend readings)
                part_list = history_dict.setdefault(part_key, [])
                part_list.append(round(slot_kwh, 3))
                if len(part_list) > 14:
                    history_dict[part_key] = part_list[-14:]
                    
                # Update legacy non-partitioned key for backward compatibility
                history_list = history_dict.setdefault(slot_key, [])
                history_list.append(round(slot_kwh, 3))
                if len(history_list) > 14:
                    history_dict[slot_key] = history_list[-14:]
                save_state_fn(cur_state)
        else:
            realtime_soc = await get_soc_fn()

        if realtime_soc is None:
            logging.warning("Could not read SoC from GivTCP.")
            return False

        # Track daily min/max SoC for accurate 23:00 end-of-day audit reporting
        try:
            load_stats_fn = getattr(opt, 'load_daily_stats', state.load_daily_stats)
            save_stats_fn = getattr(opt, 'save_daily_stats', state.save_daily_stats)
            today_str = datetime.now().astimezone().strftime('%Y-%m-%d')
            d_stats = load_stats_fn()
            if isinstance(d_stats, dict) and d_stats.get('date') == today_str:
                prev_min = d_stats.get('min_soc_today')
                prev_max = d_stats.get('max_soc_today')
                new_min = realtime_soc if prev_min is None else min(prev_min, realtime_soc)
                new_max = realtime_soc if prev_max is None else max(prev_max, realtime_soc)
                if new_min != prev_min or new_max != prev_max:
                    d_stats['min_soc_today'] = new_min
                    d_stats['max_soc_today'] = new_max
                    save_stats_fn(d_stats)
        except Exception:
            pass

        cur_state = load_state_fn()
        planned_schedule = cur_state.get("planned_soc_schedule", [])
        now_utc = datetime.now(timezone.utc)
        drift_threshold = float(getattr(config, 'SOC_DRIFT_THRESHOLD_PCT', 15.0) if config else 15.0)

        current_planned = None
        is_active_charge_slot = False
        parse_iso_fn = getattr(opt, 'parse_utc_iso', tariffs.parse_utc_iso)
        for item in planned_schedule:
            p_start = parse_iso_fn(item['start'])
            p_end = parse_iso_fn(item['end'])
            if p_start <= now_utc < p_end:
                current_planned = item.get('soc')
                is_active_charge_slot = bool(item.get('charging', False))
                break

        now_time_str = datetime.now().astimezone().strftime("%H:%M:%S")
        if isinstance(telemetry, dict) and telemetry.get('pv_power') is not None:
            pv_w = telemetry.get('pv_power', 0.0)
            load_w = telemetry.get('load_power', 0.0)
            surplus_w = pv_w - load_w
            if pv_w >= 2000.0 and surplus_w >= 1500.0 and realtime_soc < 98:
                logging.info(
                    f"⏰ [{now_time_str}] ☀️ [SOLAR GUARD 30-MIN TICK] Live PV Power ({pv_w:.0f}W) generates {surplus_w:.0f}W surplus! "
                    f"Battery is charging 100% from free solar power."
                )

        if current_planned is not None:
            has_upcoming_charge = any(
                item.get('charging')
                and now_utc <= parse_iso_fn(item['start']) < now_utc + timedelta(hours=6)
                for item in planned_schedule
            )
            pos_drift_threshold = float(
                getattr(config, 'SOC_POSITIVE_DRIFT_THRESHOLD_PCT', 25.0) if config else 25.0
            )
            action, drift = evaluate_soc_drift(
                realtime_soc=realtime_soc,
                current_planned=current_planned,
                is_active_charge_slot=is_active_charge_slot,
                drift_threshold=drift_threshold,
                positive_drift_threshold=pos_drift_threshold,
                has_upcoming_charge_slots=has_upcoming_charge,
            )
            if action == "skip_charging":
                logging.info(
                    f"⏰ [{now_time_str}] ⚡ Active charge slot in progress: live SoC ({realtime_soc}%) "
                    f"climbing toward slot target ({current_planned:.0f}%) — skipping mid-charge drift re-plan."
                )
            elif action == "replan":
                logging.warning(
                    f"⏰ [{now_time_str}] ⚡ SoC DRIFT ALERT: real-time SoC ({realtime_soc}%) vs planned SoC ({current_planned:.0f}%) "
                    f"differs by {drift:.1f}% (> threshold {drift_threshold:.1f}%). Triggering re-planning!"
                )
                return True
            elif action == "skip_positive_surplus":
                logging.info(
                    f"⏰ [{now_time_str}] Battery SoC: {realtime_soc}% vs planned {current_planned:.0f}% "
                    f"(+{drift:.1f}% surplus <= +{pos_drift_threshold:.1f}% threshold, no upcoming grid charge) — no re-planning needed"
                )
            else:
                logging.info(
                    f"⏰ [{now_time_str}] Battery SoC: {realtime_soc}% vs planned {current_planned:.0f}% "
                    f"(drift: {drift:.1f}% <= threshold {drift_threshold:.1f}%) — no re-planning needed"
                )
        else:
            logging.info(f"⏰ [{now_time_str}] Battery SoC: {realtime_soc}%  (no active plan slot found for drift comparison)")

        # Continuous Flexibility Monitoring (Axle VPP & Octopus Octoplus, ADR 0015 & ADR 0018)
        check_axle_fn = getattr(opt, 'check_axle_events', check_axle_events)
        check_octo_fn = getattr(opt, 'check_octoplus_events', check_octoplus_events)
        if await check_axle_fn(realtime_soc=realtime_soc):
            return True
        if await check_octo_fn():
            return True

        return False
    except Exception as e:
        logging.warning(f"Monitor read failed: {e}")
        return False


def evaluate_soc_drift(realtime_soc, current_planned, is_active_charge_slot=False,
                       drift_threshold=15.0, positive_drift_threshold=25.0,
                       has_upcoming_charge_slots=False):
    """Decide whether real-time vs planned SoC drift should trigger a re-plan.

    Returns (action, abs_drift) where action is one of:
    - 'skip_charging': active grid charge slot climbing toward target
    - 'skip_positive_surplus': battery is ahead of plan with no upcoming grid charge to cancel
    - 'replan': drift exceeds threshold and requires re-planning
    - 'ok': within threshold
    """
    signed_drift = realtime_soc - current_planned
    abs_drift = abs(signed_drift)
    if is_active_charge_slot and realtime_soc <= current_planned:
        return "skip_charging", abs_drift
    if signed_drift > 0 and not has_upcoming_charge_slots:
        if signed_drift > positive_drift_threshold:
            return "replan", abs_drift
        if signed_drift > drift_threshold:
            return "skip_positive_surplus", abs_drift
        return "ok", abs_drift
    if abs_drift > drift_threshold:
        return "replan", abs_drift
    return "ok", abs_drift


def compute_slots_needed(kwh_needed, max_charge_kwh_per_slot, first_slot=None, now_utc=None):
    """Calculate half-hour slots needed, compensating for elapsed minutes in an active first slot."""
    if kwh_needed <= 0 or max_charge_kwh_per_slot <= 0:
        return 0
    extra_kwh = 0.0
    if first_slot is not None:
        now = now_utc or datetime.now(timezone.utc)
        s_start = first_slot['start']
        s_end = first_slot['end']
        if s_start < now < s_end:
            slot_secs = (s_end - s_start).total_seconds()
            elapsed_secs = (now - s_start).total_seconds()
            if slot_secs > 0 and elapsed_secs > 60:
                extra_kwh = max_charge_kwh_per_slot * (elapsed_secs / slot_secs)
    return math.ceil((kwh_needed + extra_kwh) / max_charge_kwh_per_slot)


def _merge_slot_blocks(slot_list):
    """Merge contiguous half-hour slots into continuous time blocks."""
    if not slot_list:
        return []
    sorted_slots = sorted(slot_list, key=lambda s: s['start'])
    merged = []
    c_start = sorted_slots[0]['start']
    c_end = sorted_slots[0]['end']
    p0 = 0.0 if sorted_slots[0].get('is_power_up') else sorted_slots[0]['price']
    c_prices = [p0]
    for nxt in sorted_slots[1:]:
        pnxt = 0.0 if nxt.get('is_power_up') else nxt['price']
        if nxt['start'] == c_end:
            c_end = nxt['end']
            c_prices.append(pnxt)
        else:
            merged.append({'start': c_start, 'end': c_end, 'avg_price': sum(c_prices) / len(c_prices)})
            c_start = nxt['start']
            c_end = nxt['end']
            c_prices = [pnxt]
    merged.append({'start': c_start, 'end': c_end, 'avg_price': sum(c_prices) / len(c_prices)})
    return merged


def is_winter_season(dt=None):
    """Check if datetime falls within UK winter months (November through February)."""
    check_dt = dt or datetime.now().astimezone()
    return check_dt.month in (11, 12, 1, 2)


def is_winter_full_charge_enabled():
    """Determine if Winter 100% pre-charge mode is active."""
    env_val = os.environ.get('ENABLE_WINTER_FULL_CHARGE')
    if env_val is not None:
        return env_val.lower() in ('true', '1', 'yes')
    return getattr(config, 'ENABLE_WINTER_FULL_CHARGE', True) if config else True


def _find_cheap_offpeak_band(candidate_slots, reference_slots):
    """Return all non-Power-Down slots at the cheapest rate when that rate is below the median rate.

    Covers the entire cheap off-peak window (e.g. Octopus Flux 02:00-05:00 @ 15.6p vs 25.8p day),
    including any remaining off-peak slots if a re-plan runs mid-window (e.g. 04:19 -> 04:00-05:00).
    """
    eligible = [s for s in (candidate_slots or []) if not s.get('is_power_down')]
    if not eligible or len(reference_slots or []) < 2:
        return []
    all_prices_sorted = sorted(s['price'] for s in reference_slots)
    median_price = all_prices_sorted[len(all_prices_sorted) // 2]
    min_price = min(s['price'] for s in eligible)
    if min_price < median_price - 0.5:
        return [s for s in eligible if s['price'] <= min_price + 0.5]
    return []


def build_plan_candidates(day_classification, current_soc, battery_capacity,
                          upcoming_slots, total_solar_kwh, solar_comparison, export_rate,
                          total_import_kwh=0.0):
    """Generate 3 strategic candidate charging plans (Option B) for LLM evaluation.
    
    Candidate 1: Overnight Defensive Pre-Charge (guarantees defensive buffer e.g. 55%
                 to prevent 4% collapse on overcast days, while leaving 40%-50% headroom
                 for sunny surges).
    Candidate 2: Midday Dip Top-Up (pre-charge during cheap 10:00-15:30 dip before 16:00 peak).
    Candidate 3: Pure Solar Self-Consumption (zero grid draw).
    """
    candidates = []
    max_charge_rate = getattr(config, 'MAX_BATTERY_CHARGE_RATE', 3000) if config else 3000
    max_charge_kwh_per_slot = (max_charge_rate / 1000.0) * 0.5
    arbitrage_margin = getattr(config, 'ARBITRAGE_MARGIN_P', 1.5) if config else 1.5
    arbitrage_threshold = export_rate - arbitrage_margin

    negative_slots = [s for s in upcoming_slots if s['price'] < 0 and not s.get('is_power_down')]
    # Compare each slot against its OWN export rate (never the instantaneous 17:00 Flux peak export
    # rate of 29.18p, which would falsely flag 19:00-16:00 @ 25.8p as profitable arbitrage).
    arbitrage_slots = [
        s for s in upcoming_slots
        if not s.get('is_power_down')
        and not s.get('is_axle_export')
        and s['price'] < (s.get('export_rate', export_rate) - arbitrage_margin)
    ]

    # Target SoC determination based on user rules
    now_dt = upcoming_slots[0]['start'].astimezone() if upcoming_slots else datetime.now().astimezone()
    is_winter = is_winter_season(now_dt) and is_winter_full_charge_enabled()

    if day_classification == "MEDIUM_SOLAR_PARTIAL_PRECHARGE":
        # Target 55% defensive floor, leaving ~45% headroom for sunny bursts
        target_soc_opt1 = int(getattr(config, 'DEFENSIVE_HEADROOM_TARGET_SOC', 55))
        target_soc_opt2 = min(80, target_soc_opt1 + 10)
    elif day_classification == "LOW_SOLAR_GRID_PRECHARGE":
        # Overcast/winter: target 100% full pre-charge so battery is never stranded at 4%
        target_soc_opt1 = int(getattr(config, 'LOW_SOLAR_TARGET_SOC', 100) if config else 100)
        target_soc_opt2 = 90
    elif day_classification == "NEGATIVE_RATE_OPPORTUNITY":
        target_soc_opt1 = 100
        target_soc_opt2 = 100
    else:  # HIGH_SOLAR_SELF_CONSUMPTION
        target_soc_opt1 = int(current_soc)
        target_soc_opt2 = min(60, int(current_soc) + 10)

    # Determine pre-peak candidate slots relative to current execution time
    if now_dt.hour < 7:
        pre_peak_slots = [
            s for s in upcoming_slots
            if s['start'].astimezone().date() == now_dt.date() and s['start'].astimezone().hour < 7
        ]
        if not pre_peak_slots:
            pre_peak_slots = [
                s for s in upcoming_slots
                if s['start'].astimezone().date() == now_dt.date() and s['start'].astimezone().hour < 16
            ]
    elif 7 <= now_dt.hour < 16:
        # Daytime re-plan (e.g. 10:00): candidate slots MUST fall today before the 16:00 peak!
        pre_peak_slots = [
            s for s in upcoming_slots
            if s['start'].astimezone().date() == now_dt.date() and s['start'].astimezone().hour < 16
        ]
    else:
        # Evening (>= 16:00): look for overnight slots between 21:00 tonight and 07:00 tomorrow
        tomorrow_0700 = (now_dt + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
        pre_peak_slots = [
            s for s in upcoming_slots
            if s['start'].astimezone() < tomorrow_0700 and (
                s['start'].astimezone().date() > now_dt.date() or s['start'].astimezone().hour >= 21
            )
        ]

    if not pre_peak_slots:
        pre_peak_slots = [s for s in upcoming_slots if s['start'].astimezone().hour < 16]

    pre_peak_slots = [s for s in pre_peak_slots if not s.get('is_power_down')]
    has_axle_export = any(s.get('is_axle_export') for s in upcoming_slots)
    power_up_slots = [s for s in upcoming_slots if s.get('is_power_up')]
    has_power_up = bool(power_up_slots)

    # Pre-charge for Axle only if charge slots strictly precede the Axle event start
    axle_event_slots = [s for s in upcoming_slots if s.get('is_axle_export')]
    first_axle_start = min((s['start'] for s in axle_event_slots), default=None) if axle_event_slots else None
    can_precharge_axle = bool(
        first_axle_start and any(s['end'] <= first_axle_start and not s.get('is_power_down') for s in upcoming_slots)
    )

    # 1. OPTION 1: Overnight / Early Morning Pre-Charge (or Pre-Peak Defensive Window)
    if negative_slots:
        opt1_slots_raw = negative_slots
        opt1_strategy = "negative_rates"
        opt1_name = "Negative Rate Full Charge (Grid Pays You)"
        target_soc_opt1 = 100
        target_soc_opt2 = 100
        kwh_opt1 = max(0.0, (100.0 - current_soc) / 100.0 * battery_capacity)
    elif has_power_up:
        opt1_slots_raw = power_up_slots
        opt1_strategy = "power_up"
        opt1_name = "Octopus Power Up Maximum Charge (0.0p/kWh Free Electricity)"
        target_soc_opt1 = 100
        target_soc_opt2 = 100
        kwh_opt1 = max(0.0, (100.0 - current_soc) / 100.0 * battery_capacity)
    elif has_axle_export and can_precharge_axle:
        axle_pre_slots = [s for s in upcoming_slots if s['end'] <= first_axle_start and not s.get('is_power_down')]
        opt1_slots_raw = axle_pre_slots or pre_peak_slots or upcoming_slots
        opt1_strategy = "axle_flexibility"
        opt1_name = "Axle Flexibility Pre-Charge (Target 100% for 100p/kWh Export)"
        target_soc_opt1 = 100
        target_soc_opt2 = 100
        kwh_opt1 = max(0.0, (100.0 - current_soc) / 100.0 * battery_capacity)
    elif arbitrage_slots and day_classification != "MEDIUM_SOLAR_PARTIAL_PRECHARGE":
        opt1_slots_raw = arbitrage_slots
        opt1_strategy = "arbitrage"
        opt1_name = f"Arbitrage Pre-Charge (< {arbitrage_threshold:.1f}p/kWh)"
        target_soc_opt1 = max(target_soc_opt1, int(getattr(config, 'ARBITRAGE_TARGET_SOC', 100) if config else 100))
        kwh_opt1 = max(0.0, (target_soc_opt1 - current_soc) / 100.0 * battery_capacity)
    elif total_import_kwh > 0.2:
        opt1_slots_raw = pre_peak_slots
        opt1_strategy = "scheduled"
        if 7 <= now_dt.hour < 16:
            # Daytime re-plan: top up to cover peak & any Power Down / Axle events (default cap lifted to 100%)
            opt1_name = "Peak-Protection Daytime Top-Up"
            peak_target_cap = int(getattr(config, 'DAYTIME_TOPUP_MAX_TARGET_SOC', 100) if config else 100)
            target_soc_opt1 = min(peak_target_cap, max(int(current_soc), int(current_soc + (total_import_kwh / battery_capacity) * 100)))
            kwh_opt1 = max(0.0, (target_soc_opt1 - current_soc) / 100.0 * battery_capacity)
        elif is_winter and day_classification == "LOW_SOLAR_GRID_PRECHARGE":
            opt1_name = "Winter Full Pre-Charge (Target 100% @ Off-Peak)"
            target_soc_opt1 = int(getattr(config, 'LOW_SOLAR_TARGET_SOC', 100) if config else 100)
            kwh_opt1 = max(0.0, (target_soc_opt1 - (current_soc if now_dt.hour < 16 else 10)) / 100.0 * battery_capacity)
        else:
            opt1_name = f"Optimal Deficit Pre-Charge"
            effective_headroom = battery_capacity * 0.90 if now_dt.hour >= 16 else battery_capacity * (100.0 - current_soc) / 100.0
            kwh_opt1 = min(total_import_kwh * 1.10, effective_headroom)
            target_soc_opt1 = min(100, int((current_soc if now_dt.hour < 16 else 10) + (kwh_opt1 / battery_capacity) * 100))
    else:
        opt1_slots_raw = pre_peak_slots
        opt1_strategy = "midday_defensive" if (7 <= now_dt.hour < 16) else "overnight_defensive"
        if is_winter and day_classification == "LOW_SOLAR_GRID_PRECHARGE" and (now_dt.hour >= 16 or now_dt.hour < 7):
            opt1_name = "Winter Full Pre-Charge (Target 100% @ Off-Peak)"
            target_soc_opt1 = int(getattr(config, 'LOW_SOLAR_TARGET_SOC', 100) if config else 100)
        else:
            opt1_name = f"Defensive Pre-Charge (Target {target_soc_opt1}%)"
        effective_headroom = battery_capacity * 0.90 if now_dt.hour >= 16 else battery_capacity * (100.0 - current_soc) / 100.0
        kwh_opt1 = min(max(0.0, (target_soc_opt1 - (current_soc if now_dt.hour < 16 else 10)) / 100.0 * battery_capacity), effective_headroom)

    # In winter mode (LOW_SOLAR_GRID_PRECHARGE), always cover the ENTIRE cheapest off-peak window
    # (e.g. Flux 02:00-05:00 @ 15.6p) — including during daytime re-plans so tomorrow's off-peak
    # stays armed and Option 1 vs Option 4 24h simulations compare apples-to-apples.
    cheap_offpeak_band = (
        _find_cheap_offpeak_band(
            upcoming_slots if (7 <= now_dt.hour < 16) else opt1_slots_raw,
            upcoming_slots
        )
        if (is_winter and day_classification == "LOW_SOLAR_GRID_PRECHARGE") else []
    )

    first_opt1_slot = opt1_slots_raw[0] if opt1_slots_raw else None
    slots_needed_opt1 = compute_slots_needed(
        kwh_opt1, max_charge_kwh_per_slot, first_slot=first_opt1_slot
    ) if kwh_opt1 > 0 else 0
    slots_needed_opt1 = min(slots_needed_opt1, len(opt1_slots_raw))

    slots_opt1 = []
    avg_price_opt1 = 0.0
    if (slots_needed_opt1 > 0 or cheap_offpeak_band) and opt1_slots_raw:
        if opt1_strategy in ("negative_rates", "power_up", "arbitrage"):
            sorted_cheap = sorted(opt1_slots_raw, key=lambda s: s['start'])
            blocks_opt1 = _merge_slot_blocks(sorted_cheap)
            if opt1_strategy == "power_up":
                avg_price_opt1 = 0.0
            else:
                avg_price_opt1 = sum(s['price'] for s in opt1_slots_raw) / len(opt1_slots_raw)
        elif opt1_strategy == "axle_flexibility":
            # Maximize Axle VPP export (£1.00/kWh): pick cheapest pre-Axle slots, breaking ties
            # LATEST-FIRST so charging runs right up to Axle T=0 (battery enters export at 100%,
            # not drained down during an unguarded gap before the event!).
            slots_for_axle = min(len(opt1_slots_raw), max(slots_needed_opt1 + 1, 2))
            sorted_cheapest = sorted(
                opt1_slots_raw,
                key=lambda s: (s['price'], -s['start'].timestamp())
            )[:slots_for_axle]
            sorted_chronological = sorted(sorted_cheapest, key=lambda s: s['start'])
            avg_price_opt1 = sum(s['price'] for s in sorted_chronological) / len(sorted_chronological)
            blocks_opt1 = _merge_slot_blocks(sorted_chronological)
        else:
            sorted_cheapest = sorted(opt1_slots_raw, key=lambda s: s['price'])[:slots_needed_opt1]
            if cheap_offpeak_band:
                seen_starts = {s['start'] for s in sorted_cheapest}
                for s in cheap_offpeak_band:
                    if s['start'] not in seen_starts:
                        sorted_cheapest.append(s)
                        seen_starts.add(s['start'])
                if target_soc_opt1 < 100 and (is_winter or total_import_kwh > 0.2):
                    target_soc_opt1 = 100
            sorted_chronological = sorted(sorted_cheapest, key=lambda s: s['start'])
            avg_price_opt1 = sum(s['price'] for s in sorted_chronological) / len(sorted_chronological)
            blocks_opt1 = _merge_slot_blocks(sorted_chronological)

        if len(blocks_opt1) > 10:
            blocks_opt1 = sorted(blocks_opt1, key=lambda b: b['avg_price'])[:10]
            blocks_opt1 = sorted(blocks_opt1, key=lambda b: b['start'])

        slots_opt1 = [(b['start'].astimezone(), b['end'].astimezone()) for b in blocks_opt1]

    headroom_opt1 = max(0.0, battery_capacity * (1.0 - target_soc_opt1 / 100.0))
    desc_opt1 = ', '.join([f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in slots_opt1]) if slots_opt1 else 'None (current SoC meets target)'

    candidates.append({
        'id': 1,
        'name': opt1_name,
        'strategy': opt1_strategy,
        'target_soc': target_soc_opt1,
        'kwh': round(kwh_opt1, 2),
        'avg_price': round(avg_price_opt1, 2),
        'estimated_cost_pence': 0.0 if opt1_strategy == "power_up" else round(kwh_opt1 * avg_price_opt1, 1),
        'headroom_kwh': round(headroom_opt1, 2),
        'slots': slots_opt1,
        'slots_desc': desc_opt1,
        'rationale': (
            f"Negative rate import pays you to consume power (avg {avg_price_opt1:.2f}p/kWh). "
            f"Fills battery to 100% capacity so subsequent solar generation is 100% exported at {export_rate:.2f}p/kWh for double profit."
            if opt1_strategy == "negative_rates" else
            f"Electricity is 100% FREE (0.0p/kWh). Maximizes grid charging at full inverter power to charge battery to 100% capacity at £0.00 cost during the session."
            if opt1_strategy == "power_up" else
            f"Charges battery to 100% capacity before the Axle Energy Self-Dispatch event to enable maximum continuous export at 3 kW for 100.0p/kWh (£1.00/unit) VPP revenue."
            if opt1_strategy == "axle_flexibility" else
            f"Pre-charges during cheapest window (avg {avg_price_opt1:.2f}p). "
            f"Guarantees {target_soc_opt1}% defensive floor to avoid 4% collapse if overcast, "
            f"while preserving {headroom_opt1:.1f} kWh ({headroom_opt1/max(0.1, battery_capacity)*100:.0f}%) headroom for sunny bursts."
        )
    })

    # 2. OPTION 2: Midday Dip Window (10:00 - 15:30)
    if now_dt.hour < 16:
        daytime_dip_slots = [
            s for s in upcoming_slots
            if s['start'].astimezone().date() == now_dt.date() and 10 <= s['start'].astimezone().hour < 16
        ]
    else:
        tomorrow_date = now_dt.date() + timedelta(days=1)
        daytime_dip_slots = [
            s for s in upcoming_slots
            if s['start'].astimezone().date() == tomorrow_date and 10 <= s['start'].astimezone().hour < 16
        ]
    if not daytime_dip_slots:
        daytime_dip_slots = [s for s in upcoming_slots if 10 <= s['start'].astimezone().hour < 16]
    kwh_opt2 = max(0.0, (target_soc_opt2 - current_soc) / 100.0 * battery_capacity)
    slots_needed_opt2 = math.ceil(kwh_opt2 / max_charge_kwh_per_slot) if kwh_opt2 > 0 else 0
    slots_needed_opt2 = min(slots_needed_opt2, len(daytime_dip_slots))

    slots_opt2 = []
    avg_price_opt2 = 0.0
    if slots_needed_opt2 > 0 and daytime_dip_slots:
        sorted_dip = sorted(daytime_dip_slots, key=lambda s: s['price'])[:slots_needed_opt2]
        sorted_chronological2 = sorted(sorted_dip, key=lambda s: s['start'])
        avg_price_opt2 = sum(s['price'] for s in sorted_chronological2) / len(sorted_chronological2)
        blocks_opt2 = _merge_slot_blocks(sorted_chronological2)
        if len(blocks_opt2) > 10:
            blocks_opt2 = sorted(blocks_opt2, key=lambda b: b['avg_price'])[:10]
            blocks_opt2 = sorted(blocks_opt2, key=lambda b: b['start'])
        slots_opt2 = [(b['start'].astimezone(), b['end'].astimezone()) for b in blocks_opt2]

    headroom_opt2 = max(0.0, battery_capacity * (1.0 - target_soc_opt2 / 100.0))
    desc_opt2 = ', '.join([f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in slots_opt2]) if slots_opt2 else 'None'

    candidates.append({
        'id': 2,
        'name': f"Midday Dip Top-Up (Target {target_soc_opt2}%)",
        'strategy': 'midday_dip',
        'target_soc': target_soc_opt2,
        'kwh': round(kwh_opt2, 2),
        'avg_price': round(avg_price_opt2, 2),
        'estimated_cost_pence': round(kwh_opt2 * avg_price_opt2, 1),
        'headroom_kwh': round(headroom_opt2, 2),
        'slots': slots_opt2,
        'slots_desc': desc_opt2,
        'rationale': (
            f"Delays pre-charge until midday rate dip (10:00-15:30, avg {avg_price_opt2:.2f}p). "
            f"Allows morning solar to charge first; tops up before the 16:00 peak."
        )
    })

    # 3. OPTION 3: Pure Solar Self-Consumption (0p Grid Draw)
    headroom_opt3 = max(0.0, (100.0 - current_soc) / 100.0 * battery_capacity)
    candidates.append({
        'id': 3,
        'name': "Pure Solar Self-Consumption (Zero Grid Draw)",
        'strategy': 'solar_only',
        'target_soc': int(current_soc),
        'kwh': 0.0,
        'avg_price': 0.0,
        'estimated_cost_pence': 0.0,
        'headroom_kwh': round(headroom_opt3, 2),
        'slots': [],
        'slots_desc': "None",
        'rationale': (
            "0p grid import cost. Preserves 100% available headroom for solar. "
            + ("Recommended on clear high solar days." if day_classification == "HIGH_SOLAR_SELF_CONSUMPTION" else
               "HIGH RISK in autumn: if solar underperforms, battery will collapse to 4% and import at 30p-40p peak rates.")
        )
    })

    return candidates


def _overlay_flexibility_events(upcoming_slots, now_utc, opt, fetch_export_fn):
    """Fetch Octoplus & Axle VPP events and annotate upcoming_slots with flags & export rates."""
    has_octo_creds = bool(
        (getattr(config, 'OCTOPUS_ACCOUNT_NUMBER', None) or getattr(config, 'OCTOPUS_ACCOUNT_ID', None))
        and getattr(config, 'OCTOPUS_API_KEY', None)
    ) if config else False
    if has_octo_creds:
        logging.info("Checking Octopus Octoplus sessions from: https://api.backend.octopus.energy/v1/graphql/")
    else:
        logging.info("Checking Octopus Octoplus sessions via Home Assistant integration...")

    fetch_octoplus_fn = getattr(opt, 'fetch_live_octoplus_sessions', octoplus.fetch_live_octoplus_sessions)
    live_sessions = fetch_octoplus_fn() if fetch_octoplus_fn else []
    if live_sessions:
        for sess in live_sessions:
            if sess.get('end') and sess['end'] > now_utc:
                stype = sess.get('session_type')
                s_str = sess['start'].astimezone().strftime('%m-%d %H:%M')
                e_str = sess['end'].astimezone().strftime('%H:%M')
                if stype == 'power_down':
                    pts = sess.get('reward_points', 0)
                    logging.info(
                        f"⚡ [OCTOPLUS] Detected Power Down session: {sess.get('code')} "
                        f"({s_str} - {e_str}, {pts} OctoPoints/kWh). Enforcing zero grid import."
                    )
                elif stype == 'power_up':
                    if sess.get('is_joined') is False:
                        logging.info(
                            f"ℹ️ [OCTOPLUS] Available Power Up / Happy Hour event {sess.get('code')} "
                            f"({s_str} - {e_str}) detected, but account is NOT booked/joined. Skipping."
                        )
                        continue
                    logging.info(
                        f"⚡ [OCTOPLUS] Detected Power Up session: {sess.get('code')} "
                        f"({s_str} - {e_str}, Free Electricity). Prioritizing 100% battery pre-charge."
                    )

        for s in upcoming_slots:
            s['tariff_price'] = s['price']
            if octoplus.is_power_up_slot_dt(s['start'], s['end'], live_sessions):
                s['is_power_up'] = True
            if octoplus.is_power_down_slot_dt(s['start'], s['end'], live_sessions):
                s['is_power_down'] = True
    else:
        logging.info("Octopus Octoplus: Polled successfully — no active or upcoming sessions scheduled.")

    axle_event = None
    if axle.is_axle_enabled():
        logging.info("Checking Axle Energy Self-Dispatch events from: https://api.axle.energy/vpp/home-assistant/event")
        fetch_axle_fn = getattr(opt, 'fetch_axle_event', axle.fetch_axle_event)
        axle_event = fetch_axle_fn() if fetch_axle_fn else None
        if axle_event and axle_event.get('start') and axle_event.get('end'):
            a_start_str = axle_event['start'].astimezone().strftime('%m-%d %H:%M')
            a_end_str = axle_event['end'].astimezone().strftime('%H:%M')
            direction = axle_event.get('import_export', 'export')
            logging.info(
                f"⚡ [AXLE VPP] Active/Upcoming Axle Self-Dispatch Event: {a_start_str} - {a_end_str} ({direction.upper()})."
            )
            if direction == 'export':
                reward_p = float(getattr(config, 'AXLE_EXPORT_REWARD_P', 100.0) if config else 100.0)
                for s in upcoming_slots:
                    if axle_event['start'] <= s['start'] < axle_event['end']:
                        s['is_axle_export'] = True
                        s['export_rate'] = reward_p
        else:
            logging.info("Axle Energy VPP: Polled successfully — no active or upcoming flexibility events scheduled.")

    for s in upcoming_slots:
        if 'export_rate' not in s:
            try:
                s['export_rate'] = fetch_export_fn(s['start'])
            except TypeError:
                s['export_rate'] = fetch_export_fn()

    return live_sessions, axle_event


def _simulate_base_no_charge(
    upcoming_slots, telemetry, solar_forecasts, load_history,
    battery_capacity, max_charge_kwh_per_slot, min_energy, current_energy,
    get_solar_kwh_fn, get_load_kwh_fn,
):
    """Run the 24-hour no-grid-charge baseline physical simulation and log the slot table."""
    max_energy = battery_capacity
    energy = current_energy
    import_needed_slots = []
    imports = []

    for idx, slot in enumerate(upcoming_slots):
        if idx == 0 and telemetry and 'pv_power' in telemetry and 'load_power' in telemetry:
            solar_kwh = (telemetry['pv_power'] / 1000.0) * 0.5
            load_kwh = (telemetry['load_power'] / 1000.0) * 0.5
            logging.info(
                f"Using live inverter telemetry for slot 0: "
                f"PV={telemetry['pv_power']:.0f}W ({solar_kwh:.2f}kWh), "
                f"Load={telemetry['load_power']:.0f}W ({load_kwh:.2f}kWh)"
            )
        else:
            solar_kwh = get_solar_kwh_fn(slot['start'], slot['end'], solar_forecasts)
            load_kwh = get_load_kwh_fn(slot['start'], slot['end'], load_history)
        net = load_kwh - solar_kwh

        iboost_divert = 0.0
        grid_export = 0.0
        import_needed = 0.0

        if slot.get('is_axle_export'):
            force_discharge = min(max_charge_kwh_per_slot, max(0.0, energy - min_energy))
            energy -= force_discharge
            if net < 0:
                grid_export = (-net) + force_discharge
            elif force_discharge >= net:
                grid_export = force_discharge - net
            else:
                import_needed = net - force_discharge
        elif net < 0:
            excess_solar = -net
            solar_charge = min(excess_solar, max_charge_kwh_per_slot, max_energy - energy)
            energy += solar_charge
            remaining_excess = excess_solar - solar_charge
            max_iboost_kwh = (getattr(config, 'IBOOST_MAX_DIVERT_RATE', 3000) / 1000.0 if config else 3.0) * 0.5
            iboost_divert = min(remaining_excess, max_iboost_kwh)
            grid_export = remaining_excess - iboost_divert
        else:
            discharge = min(net, energy - min_energy)
            energy -= discharge
            import_needed = net - discharge

        batt_soc = (energy / battery_capacity) * 100.0
        imports.append({
            'slot': slot,
            'import_needed': import_needed,
            'solar': solar_kwh,
            'load': load_kwh,
            'batt_soc': batt_soc,
            'iboost': iboost_divert,
            'export': grid_export,
        })
        if import_needed > 0:
            import_needed_slots.append({'slot': slot, 'kwh': import_needed, 'price': slot['price']})

    logging.info("--- 24-Hour Base Simulation (No Grid Charge) ---")
    logging.info(f"{'Date/Time':<10} | {'Price':<12} | {'Solar':<6} | {'Load':<6} | {'Battery':<7} | {'iBoost':<6} | {'Export':<6} | {'Import':<6}")
    logging.info("-" * 81)
    for imp in imports:
        time_str = imp['slot']['start'].astimezone().strftime('%m-%d %H:%M')
        raw_price = imp['slot'].get('tariff_price', imp['slot']['price'])
        if imp['slot'].get('is_power_up'):
            price_str = f"{raw_price:.1f}p [FREE]"
        elif imp['slot'].get('is_power_down'):
            price_str = f"{raw_price:.1f}p [DOWN]"
        elif imp['slot'].get('is_axle_export'):
            price_str = f"{raw_price:.1f}p [VPP]"
        else:
            price_str = f"{raw_price:.1f}p"
        iboost = f"{imp['iboost']:.2f}" if imp['iboost'] > 0 else "-"
        export = f"{imp['export']:.2f}" if imp['export'] > 0 else "-"
        imp_val = f"{imp['import_needed']:.2f}" if imp['import_needed'] > 0 else "-"
        logging.info(
            f"{time_str:<10} | {price_str:<12} | {imp['solar']:.2f}   | {imp['load']:.2f}   | "
            f"{imp['batt_soc']:.0f}%".ljust(7) + f" | {iboost:<6} | {export:<6} | {imp_val:<6}"
        )

    total_import_kwh = sum(i['kwh'] for i in import_needed_slots)
    total_iboost_kwh = sum(i['iboost'] for i in imports)
    total_export_kwh = sum(i['export'] for i in imports)

    if upcoming_slots:
        sim_start = upcoming_slots[0]['start']
        sim_end = upcoming_slots[-1]['end']
        total_solar_kwh = sum(
            f['kwh'] for f in solar_forecasts
            if sim_start <= f.get('time', f.get('start', sim_start)) <= sim_end
        )
    else:
        total_solar_kwh = sum(f['kwh'] for f in solar_forecasts)

    logging.info("--- Simulation Summary ---")
    logging.info(f"Total Grid Import Needed:  {total_import_kwh:.2f} kWh")
    logging.info(f"Expected iBoost Diversion: {total_iboost_kwh:.2f} kWh")
    logging.info(f"Expected Grid Export:      {total_export_kwh:.2f} kWh")
    return imports, import_needed_slots, total_import_kwh, total_solar_kwh


def classify_day(upcoming_slots, imports, current_soc, battery_capacity, total_solar_kwh, negative_slots):
    """Classify the upcoming day into one of 4 weather/tariff strategy tiers."""
    available_capacity_kwh = max(0.0, (100.0 - current_soc) / 100.0 * battery_capacity)
    daytime_solar_surplus_kwh = sum(
        max(0.0, imp['solar'] - imp['load'])
        for imp in imports if imp['slot']['start'].astimezone().hour < 16
    )

    now_dt = upcoming_slots[0]['start'].astimezone() if upcoming_slots else datetime.now().astimezone()
    is_daytime = 7 <= now_dt.hour < 16
    solar_self_sufficient = (
        daytime_solar_surplus_kwh >= available_capacity_kwh
        and available_capacity_kwh > 0.3
        and total_solar_kwh >= (8.0 if is_daytime else 15.0)
    )

    is_winter = is_winter_season(now_dt) and is_winter_full_charge_enabled()

    medium_solar_day = (
        (0.35 * available_capacity_kwh <= daytime_solar_surplus_kwh or total_solar_kwh < 15.0)
        and total_solar_kwh >= 4.0
        and not solar_self_sufficient
        and not is_winter
    )

    if negative_slots:
        day_classification = "NEGATIVE_RATE_OPPORTUNITY"
    elif solar_self_sufficient:
        day_classification = "HIGH_SOLAR_SELF_CONSUMPTION"
    elif medium_solar_day:
        day_classification = "MEDIUM_SOLAR_PARTIAL_PRECHARGE"
    else:
        day_classification = "LOW_SOLAR_GRID_PRECHARGE"

    logging.info(
        f"☀️ [DAY CLASSIFICATION] {day_classification} "
        f"(Forecast Surplus: {daytime_solar_surplus_kwh:.2f} kWh | Deficit: {available_capacity_kwh:.2f} kWh | Solar Total: {total_solar_kwh:.2f} kWh)"
    )
    return day_classification


def _score_and_augment_candidates(
    candidates, upcoming_slots, sim_inputs, battery_capacity, min_soc, planner_settings
):
    """Attach simulated blended costs to each candidate and append a cost-optimised search candidate if cheaper."""
    def _attach_sim(cand, mask, target_energy):
        score, cen, pes = planner.score_plan(sim_inputs, mask, target_energy, planner_settings)
        cand['sim_score_p'] = round(score, 1)
        cand['sim_cost_p'] = round(cen['net_cost_p'], 1)
        cand['sim_cost_pessimistic_p'] = round(pes['net_cost_p'], 1)
        cand['sim_min_soc'] = round(cen['min_soc'], 1)
        cand['sim_export_kwh'] = round(cen['export_kwh'], 2)

    for c in candidates:
        c_mask = planner.slots_in_windows(upcoming_slots, c.get('slots'))
        c_target = (100 if c.get('strategy') == 'negative_rates' else c.get('target_soc', 100)) / 100.0 * battery_capacity
        _attach_sim(c, c_mask, c_target if any(c_mask) else None)

    try:
        best = planner.search_best_plan(
            sim_inputs,
            eligible_mask=[not s.get('is_power_down') for s in upcoming_slots],
            capacity=battery_capacity,
            reserve_pct=min_soc,
            settings=planner_settings,
        )
        best_rule_score = min(c['sim_score_p'] for c in candidates)
        if best['target_soc'] and best['score'] < best_rule_score - planner_settings['min_improvement_p']:
            chosen = [s for s, m in zip(upcoming_slots, best['mask']) if m]
            blocks = _merge_slot_blocks(chosen)
            s_slots = [(b['start'].astimezone(), b['end'].astimezone()) for b in blocks]
            avg_p = sum(0.0 if s.get('is_power_up') else s['price'] for s in chosen) / len(chosen)
            g_kwh = best['central']['grid_charge_kwh']
            search_cand = {
                'id': max(c['id'] for c in candidates) + 1,
                'name': f"Cost-Optimised Search (Target {best['target_soc']}%)",
                'strategy': 'cost_optimised',
                'target_soc': int(best['target_soc']),
                'kwh': round(g_kwh, 2),
                'avg_price': round(avg_p, 2),
                'estimated_cost_pence': round(g_kwh * avg_p, 1),
                'headroom_kwh': round(max(0.0, battery_capacity * (1 - best['target_soc'] / 100.0)), 2),
                'slots': s_slots,
                'slots_desc': ', '.join(f"{a.strftime('%H:%M')}-{b.strftime('%H:%M')}" for a, b in s_slots),
                'rationale': (
                    f"Lowest simulated cost from searching target SoC x cheapest slots, including "
                    f"{planner_settings['efficiency']*100:.0f}% round-trip efficiency, solar spill and a "
                    f"{planner_settings['pessimistic_weight']*100:.0f}% weighting to a pessimistic solar outcome."
                ),
            }
            _attach_sim(search_cand, best['mask'], best['target_soc'] / 100.0 * battery_capacity)
            candidates.append(search_cand)
    except Exception as e:
        logging.warning(f"Plan search failed, continuing with rule-based candidates: {e}")

    logging.info(f"Generated {len(candidates)} Candidate Charging Strategies for AI Evaluation (Option B):")
    for c in candidates:
        logging.info(
            f"  • Option {c['id']}: [{c['name']}] Target {c['target_soc']}% | {c['kwh']} kWh | Headroom: {c['headroom_kwh']} kWh "
            f"| Sim net cost: {c.get('sim_cost_p', 0):.1f}p (pessimistic {c.get('sim_cost_pessimistic_p', 0):.1f}p, "
            f"blended {c.get('sim_score_p', 0):.1f}p) | Slots: {c['slots_desc']}"
        )
    return candidates


def _resolve_selected_candidate(candidates, approve, sel_id, day_classification, total_import_kwh):
    """Apply veto overrides, safety fallbacks, and shadow cost comparison to select the final plan."""
    selected_candidate = next((c for c in candidates if c['id'] == sel_id), candidates[0])

    if not approve and selected_candidate.get('avg_price', 0.0) < 0.0:
        logging.info(f"⚡ OVERRIDING LLM VETO: candidate cost is negative ({selected_candidate['avg_price']:.2f}p/kWh). Proceeding with plan.")
        approve = True
    elif not approve:
        if day_classification in ("LOW_SOLAR_GRID_PRECHARGE", "MEDIUM_SOLAR_PARTIAL_PRECHARGE") or total_import_kwh > 0.2:
            logging.warning(
                f"LLM vetoed candidate {selected_candidate['id']}, but day classification is {day_classification} "
                f"(import deficit {total_import_kwh:.2f} kWh). Falling back to deterministic Option 1 safety plan."
            )
            selected_candidate = candidates[0]
            approve = True
        else:
            solar_only = next((c for c in candidates if c.get('strategy') == 'solar_only'), candidates[-1])
            logging.info(f"LLM vetoed candidate {selected_candidate['id']} on high solar day — falling back to Option {solar_only['id']} (Solar self-consumption).")
            selected_candidate = solar_only

    scored = [c for c in candidates if 'sim_score_p' in c]
    if scored and 'sim_score_p' in selected_candidate:
        cheapest = min(scored, key=lambda c: c['sim_score_p'])
        gap = selected_candidate['sim_score_p'] - cheapest['sim_score_p']
        selected_candidate['sim_gap_to_cheapest_p'] = round(gap, 1)
        if cheapest['id'] != selected_candidate['id']:
            logging.info(
                f"📊 [SHADOW] Selected Option {selected_candidate['id']} is {gap:.1f}p above cheapest simulated "
                f"Option {cheapest['id']} ({cheapest['name']})."
            )
        else:
            logging.info(f"📊 [SHADOW] Selected Option {selected_candidate['id']} is the cheapest simulated plan.")

    slots_to_apply = selected_candidate.get('slots', [])
    target_soc_to_apply = selected_candidate.get('target_soc', 100)
    if selected_candidate.get('strategy') == "negative_rates" or selected_candidate.get('avg_price', 0.0) < 0.0:
        target_soc_to_apply = 100

    return selected_candidate, approve, slots_to_apply, target_soc_to_apply


async def _coordinate_axle_discharge(
    axle_event, now_utc, set_discharge_fn, force_export_fn, load_state_fn, save_state_fn
):
    """Coordinate Just-In-Time Axle Timed Export arming, live /forceExport, and Eco mode restoration."""
    if axle_event and axle_event.get('start') and axle_event.get('end') and axle_event.get('import_export') == 'export':
        if axle_event['end'] > now_utc and axle_event['start'] < now_utc + timedelta(hours=24):
            a_start = axle_event['start'].astimezone()
            a_end = axle_event['end'].astimezone()
            arm_at = axle_event['start'] - timedelta(minutes=AXLE_EXPORT_ARM_LEAD_MINUTES)
            cur_state = load_state_fn()
            if now_utc >= arm_at:
                rate_w = givtcp.get_effective_export_rate_w()
                reserve_floor = int(getattr(config, 'BATTERY_RESERVE_PERCENT', 10) if config else 10)
                await set_discharge_fn(a_start, a_end, discharge_target=reserve_floor, discharge_rate_w=rate_w)
                cur_state['axle_export_armed'] = axle_event['start'].isoformat()
                if now_utc >= axle_event['start'] and cur_state.get('axle_force_export_triggered') != axle_event['start'].isoformat():
                    rem_mins = max(1, int((axle_event['end'] - now_utc).total_seconds() // 60))
                    await force_export_fn(rem_mins, discharge_rate_w=rate_w)
                    cur_state['axle_force_export_triggered'] = axle_event['start'].isoformat()
            else:
                arm_local_str = arm_at.astimezone().strftime('%H:%M')
                logging.info(
                    f"⏳ [AXLE VPP] Export event {a_start.strftime('%H:%M')}-{a_end.strftime('%H:%M')} is >{AXLE_EXPORT_ARM_LEAD_MINUTES}m away — "
                    f"keeping inverter in Eco mode (Timed Export will auto-arm at {arm_local_str})."
                )
                await set_discharge_fn(None, None)
                cur_state.pop('axle_export_armed', None)
                cur_state.pop('axle_force_export_triggered', None)
            cur_state['active_axle_event_end'] = axle_event['end'].isoformat()
            cur_state['tracked_axle_event_start'] = axle_event['start'].isoformat()
            save_state_fn(cur_state)
        else:
            await set_discharge_fn(None, None)
    else:
        cur_state = load_state_fn()
        if cur_state.get('active_axle_event_end') or cur_state.get('axle_export_armed'):
            await set_discharge_fn(None, None)
            _clear_axle_state(cur_state)
            save_state_fn(cur_state)


def _persist_plan_and_stats(
    opt, upcoming_slots, imports, sim_inputs, planner_settings,
    slots_to_apply, approve, target_soc_to_apply, battery_capacity,
    action, selected_candidate, day_classification, weather_commentary,
    current_soc, total_solar_kwh, export_rate, candidates, score, reason,
    load_state_fn, save_state_fn, record_plan_fn,
):
    """Persist planned SoC trajectory, last plan snapshot, and daily telemetry stats."""
    applied_mask = planner.slots_in_windows(upcoming_slots, slots_to_apply if (approve and slots_to_apply) else [])
    sim_common = {k: v for k, v in sim_inputs.items() if k != 'solar'}
    planned_run = planner.simulate_plan(
        sim_inputs['solar'],
        charge_mask=applied_mask,
        target_energy=(target_soc_to_apply / 100.0) * battery_capacity,
        efficiency=planner_settings['efficiency'],
        **sim_common,
    )
    planned_soc_schedule = [
        {
            'start': imp['slot']['start'].isoformat(),
            'end': imp['slot']['end'].isoformat(),
            'soc': round(soc_v, 1),
            'charging': bool(is_chg),
        }
        for imp, soc_v, is_chg in zip(imports, planned_run['soc'], applied_mask)
    ]

    cur_state = load_state_fn()
    cur_state['planned_soc_schedule'] = planned_soc_schedule
    save_state_fn(cur_state)

    record_plan_fn(
        action=action,
        branch=selected_candidate.get('strategy', 'candidate_selection'),
        day_classification=day_classification,
        weather_risk_commentary=weather_commentary,
        current_soc=current_soc,
        solar_forecast_kwh=total_solar_kwh,
        export_rate=export_rate,
        candidate_options=candidates,
        selected_candidate_id=selected_candidate.get('id', 1),
        selected_candidate=selected_candidate,
        min_rate=min(s['price'] for s in upcoming_slots) if upcoming_slots else None,
        max_rate=max(s['price'] for s in upcoming_slots) if upcoming_slots else None,
        charge_window={
            "multi_slots": [f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in slots_to_apply],
            "kwh": selected_candidate.get('kwh', 0.0),
            "avg_price": selected_candidate.get('avg_price', 0.0),
            "target_soc": target_soc_to_apply,
            "headroom_kwh": selected_candidate.get('headroom_kwh', 0.0),
        } if slots_to_apply and approve else None,
        llm_approve=approve,
        llm_score=score,
        llm_reason=reason,
    )

    try:
        load_daily_stats_fn = getattr(opt, 'load_daily_stats', state.load_daily_stats)
        save_daily_stats_fn = getattr(opt, 'save_daily_stats', state.save_daily_stats)
        init_daily_stats_fn = getattr(opt, 'init_daily_stats', state.init_daily_stats)
        update_daily_stats_fn = getattr(opt, 'update_daily_stats', state.update_daily_stats)

        today_str = datetime.now().astimezone().date().isoformat()
        daily_stats = load_daily_stats_fn()
        if not daily_stats or daily_stats.get('date') != today_str:
            daily_stats = init_daily_stats_fn(today_str, current_soc)

        charge_win_stats = None
        if slots_to_apply and approve:
            charge_win_stats = {
                'start': slots_to_apply[0][0].isoformat(),
                'end': slots_to_apply[-1][1].isoformat(),
                'kwh': selected_candidate.get('kwh', 0.0),
                'avg_price': selected_candidate.get('avg_price', 0.0),
                'target_soc': target_soc_to_apply,
            }

        run_data = {
            'soc': current_soc,
            'solar_kwh': total_solar_kwh,
            'iboost_kwh': (getattr(config, 'IBOOST_MAX_DIVERT_RATE', 3000) / 1000.0) if config else 3.0,
            'min_rate': min(s['price'] for s in upcoming_slots) if upcoming_slots else None,
            'max_rate': max(s['price'] for s in upcoming_slots) if upcoming_slots else None,
            'charge_window': charge_win_stats,
            'day_classification': day_classification,
            'weather_risk_commentary': weather_commentary,
            'candidate_options': candidates,
            'selected_candidate': selected_candidate,
            'selected_candidate_id': selected_candidate.get('id', 1),
            'llm_reason': reason,
            'llm_score': score,
        }
        save_daily_stats_fn(update_daily_stats_fn(daily_stats, run_data))
    except Exception as e:
        logging.warning(f"Could not update daily stats: {e}")


async def run_optimization():
    """Main Optimization Engine pipeline: ingest -> simulate -> classify -> score -> select -> apply -> persist."""
    logging.info(f"===== ENERGY OPTIMIZATION RUN (v{__version__}) =====")

    opt = _op()
    fetch_agile_fn = getattr(opt, 'fetch_agile_rates', tariffs.fetch_agile_rates)
    fetch_solar_fn = getattr(opt, 'fetch_parallel_solar_forecasts', solar.fetch_parallel_solar_forecasts)
    get_solar_kwh_fn = getattr(opt, 'get_solar_kwh_for_slot', solar.get_solar_kwh_for_slot)
    get_load_kwh_fn = getattr(opt, 'get_load_kwh_for_slot', profiler.get_load_kwh_for_slot)
    get_telemetry_fn = getattr(opt, 'get_inverter_telemetry', givtcp.get_inverter_telemetry)
    get_soc_fn = getattr(opt, 'get_inverter_soc', givtcp.get_inverter_soc)
    fetch_export_fn = getattr(opt, 'fetch_export_rate', tariffs.fetch_export_rate)
    chatgpt_select_fn = getattr(opt, 'chatgpt_select_candidate', llm.chatgpt_select_candidate)
    record_plan_fn = getattr(opt, '_record_plan', state._record_plan)
    set_slots_fn = getattr(opt, 'set_inverter_charge_slots', givtcp.set_inverter_charge_slots)
    set_discharge_fn = getattr(opt, 'set_inverter_discharge_slot', givtcp.set_inverter_discharge_slot)
    force_export_fn = getattr(opt, 'trigger_force_export', givtcp.trigger_force_export)
    load_state_fn = getattr(opt, 'load_state', state.load_state)
    save_state_fn = getattr(opt, 'save_state', state.save_state)

    # 1. Fetch upcoming 24h tariff slots & overlay Octoplus / Axle flexibility events
    rates = fetch_agile_fn()
    if not rates:
        logging.error("Could not retrieve Agile rates. Aborting optimization.")
        return

    now_utc = datetime.now(timezone.utc)
    upcoming_slots = [r for r in rates if r['end'] > now_utc][:48]
    if not upcoming_slots:
        logging.error("No upcoming Agile rate slots available. Aborting.")
        return

    live_sessions, axle_event = _overlay_flexibility_events(upcoming_slots, now_utc, opt, fetch_export_fn)

    # 2. Fetch solar ensemble & live GivTCP battery telemetry
    solar_forecasts, solar_comparison = fetch_solar_fn()
    telemetry = await get_telemetry_fn()
    current_soc = telemetry['soc'] if (telemetry and 'soc' in telemetry) else await get_soc_fn()
    if current_soc is None:
        logging.error(
            "Cannot plan without a valid battery SoC reading. Aborting this optimization run. "
            "The tracker will retry on the next tick. Check GivTCP is running at "
            f"{getattr(config, 'GIVTCP_URL', '(not set)') if config else '(not set)'}."
        )
        return

    # 3. Run 24-hour baseline (no-grid-charge) simulation
    battery_capacity = float(getattr(config, 'BATTERY_CAPACITY_KWH', 9.5) if config else 9.5)
    max_charge_rate = getattr(config, 'MAX_BATTERY_CHARGE_RATE', 3000) if config else 3000
    max_charge_kwh_per_slot = (max_charge_rate / 1000.0) * 0.5
    min_soc = float(getattr(config, 'BATTERY_RESERVE_PERCENT', 10) if config else 10)
    min_energy = battery_capacity * (min_soc / 100.0)
    current_energy = battery_capacity * (current_soc / 100.0)
    load_history = load_state_fn().get('load_profile_history')

    imports, _, total_import_kwh, total_solar_kwh = _simulate_base_no_charge(
        upcoming_slots, telemetry, solar_forecasts, load_history,
        battery_capacity, max_charge_kwh_per_slot, min_energy, current_energy,
        get_solar_kwh_fn, get_load_kwh_fn,
    )

    # 4. Arbitrage checks & weather-adaptive day classification
    export_rate = fetch_export_fn()
    margin = getattr(config, 'ARBITRAGE_MARGIN_P', 1.5) if config else 1.5
    negative_slots = [s for s in upcoming_slots if s['price'] < 0]
    logging.info(f"Export rate now: {export_rate:.2f}p/kWh  |  Arbitrage threshold: <{export_rate - margin:.2f}p")
    if negative_slots:
        logging.info(f"⚡ NEGATIVE RATE ALERT: {len(negative_slots)} slot(s) — grid pays YOU!")
        for ns in negative_slots[:8]:
            logging.info(f"  • {ns['start'].astimezone().strftime('%m-%d %H:%M')} @ {ns['price']:.2f}p/kWh")

    day_classification = classify_day(
        upcoming_slots, imports, current_soc, battery_capacity, total_solar_kwh, negative_slots
    )

    # 5. Build, simulate, cost & search candidate strategies
    candidates = build_plan_candidates(
        day_classification=day_classification,
        current_soc=current_soc,
        battery_capacity=battery_capacity,
        upcoming_slots=upcoming_slots,
        total_solar_kwh=total_solar_kwh,
        solar_comparison=solar_comparison,
        export_rate=export_rate,
        total_import_kwh=total_import_kwh,
    )
    planner_settings = planner.get_planner_settings()
    sim_prices = [0.0 if s.get('is_power_up') else s['price'] for s in upcoming_slots]
    iboost_slot_kwh = (getattr(config, 'IBOOST_MAX_DIVERT_RATE', 3000) / 1000.0 if config else 3.0) * 0.5
    sim_inputs = {
        'solar': [i['solar'] for i in imports],
        'load': [i['load'] for i in imports],
        'prices': sim_prices,
        'export_rates': [s.get('export_rate', export_rate) for s in upcoming_slots],
        'capacity': battery_capacity,
        'start_energy': current_energy,
        'reserve_energy': min_energy,
        'max_rate_kwh': max_charge_kwh_per_slot,
        'iboost_kwh': iboost_slot_kwh,
        'force_export_mask': [bool(s.get('is_axle_export')) for s in upcoming_slots],
        'value_rate': planner.end_value_rate(sim_prices),
    }
    candidates = _score_and_augment_candidates(
        candidates, upcoming_slots, sim_inputs, battery_capacity, min_soc, planner_settings
    )

    # 6. Select winning strategy via LLM + deterministic guardrails
    approve, sel_id, score, reason, weather_commentary = chatgpt_select_fn(
        day_classification=day_classification,
        current_soc=current_soc,
        battery_capacity_kwh=battery_capacity,
        total_solar_kwh=total_solar_kwh,
        solar_comparison=solar_comparison,
        candidates=candidates,
        upcoming_slots=upcoming_slots,
        export_rate=export_rate,
        live_sessions=live_sessions,
        axle_event=axle_event,
    )
    selected_candidate, approve, slots_to_apply, target_soc_to_apply = _resolve_selected_candidate(
        candidates, approve, sel_id, day_classification, total_import_kwh
    )

    # Winter Off-Peak Guarantee (applies across ALL selected options):
    # In winter (Nov-Feb), whenever a multi-hour cheap off-peak window (e.g. Flux 02:00-05:00 @ 15.6p)
    # is present in the upcoming horizon, ALWAYS include it at 100% SoC so the battery charges to 100%
    # and the house runs directly off cheap off-peak grid power regardless of which option was picked.
    now_local = upcoming_slots[0]['start'].astimezone() if upcoming_slots else datetime.now().astimezone()
    if (
        is_winter_season(now_local)
        and is_winter_full_charge_enabled()
        and day_classification == "LOW_SOLAR_GRID_PRECHARGE"
        and not (7 <= now_local.hour < 16)
    ):
        winter_offpeak_band = _find_cheap_offpeak_band(upcoming_slots, upcoming_slots)
        if winter_offpeak_band:
            offpeak_blocks = _merge_slot_blocks(sorted(winter_offpeak_band, key=lambda s: s['start']))
            offpeak_windows = [(b['start'].astimezone(), b['end'].astimezone()) for b in offpeak_blocks]
            existing_windows = list(slots_to_apply or [])
            # Merge off-peak windows with any existing windows (avoiding duplicates/overlaps)
            combined = sorted(existing_windows + offpeak_windows, key=lambda w: w[0])
            merged_windows = []
            for ws, we in combined:
                if merged_windows and ws <= merged_windows[-1][1]:
                    merged_windows[-1] = (merged_windows[-1][0], max(merged_windows[-1][1], we))
                else:
                    merged_windows.append((ws, we))
            if merged_windows != existing_windows or not approve or (target_soc_to_apply or 0) < 100:
                win_desc = ', '.join(f"{a.strftime('%H:%M')}-{b.strftime('%H:%M')}" for a, b in offpeak_windows)
                logging.info(
                    f"❄️ [WINTER OFF-PEAK GUARANTEE] Ensuring full cheap off-peak window ({win_desc}) "
                    f"is scheduled at 100% SoC across all options."
                )
            slots_to_apply = merged_windows
            target_soc_to_apply = max(int(target_soc_to_apply or 0), 100)
            approve = True

    score_str = f"{score}/10" if score is not None else "n/a"
    logging.info(
        f"Selected Strategy: Option {selected_candidate['id']} [{selected_candidate['name']}] "
        f"| approve={approve} | score={score_str} | reason={reason}"
    )
    if weather_commentary and weather_commentary != "N/A":
        logging.info(f"LLM weather commentary: {weather_commentary}")

    # 7. Apply charge slots & Just-In-Time Axle VPP discharge coordination
    if slots_to_apply and approve:
        logging.info(f"Programming {len(slots_to_apply)} charge block(s) with target {target_soc_to_apply}% SoC...")
        action = "charge"
        await set_slots_fn(slots_to_apply, charge_target=target_soc_to_apply)
    else:
        logging.info("Zero grid charge programmed (relying on solar PV and existing battery).")
        action = "no_charge"
        await set_slots_fn(None, None)

    await _coordinate_axle_discharge(
        axle_event, now_utc, set_discharge_fn, force_export_fn, load_state_fn, save_state_fn
    )

    # 8. Persist planned SoC trajectory & daily stats
    _persist_plan_and_stats(
        opt, upcoming_slots, imports, sim_inputs, planner_settings,
        slots_to_apply, approve, target_soc_to_apply, battery_capacity,
        action, selected_candidate, day_classification, weather_commentary,
        current_soc, total_solar_kwh, export_rate, candidates, score, reason,
        load_state_fn, save_state_fn, record_plan_fn,
    )
    return
