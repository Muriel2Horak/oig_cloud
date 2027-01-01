import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/data/ha-client', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/data/ha-client')>();
  real.haClient.getHass = () => new Promise(() => {});
  real.haClient.fetchOIGAPI = () => Promise.resolve(null);
  return real;
});

import { wizardValues } from '@/data/ev-data';
import '@/ui/features/ev';
import '@/ui/app';

// Characterization of the variants the other car tests do not reach.

const slots = (count: number) => Array.from({ length: count }, (_, i) => ({
  start: new Date(Date.parse('2026-11-16T00:00:00+01:00') + i * 900_000).toISOString(),
  energy_kwh: 0, pv_kwh: 0, grid_kwh: 0, power_kw: 0, price: 4, cost_czk: 0, estimated: false,
}));
const plan = {
  status: 'no_need', target_soc_pct: 80, deadline: null, needed_kwh: 0, planned_kwh: 0, shortfall_kwh: 0,
  opportunistic_kwh: 0, cost_czk: 0, soc_at_deadline_pct: 80, charge_now: false, next_start: null, slots: [],
};
const day = (date: string, precondition: boolean | null) => ({
  date, source: 'profile', departure: null, need_pct: 10, full_charge: false, holiday: null, precondition,
});

async function mount(data: object, state: object = {}): Promise<ShadowRoot> {
  const el = document.createElement('oig-ev-tab');
  Object.assign(el, { data: { enabled: true, ...data } }, state);
  document.body.appendChild(el);
  await el.updateComplete;
  return el.shadowRoot!;
}

afterEach(() => { document.body.innerHTML = ''; });

describe('oig-ev-tab variants', () => {
  it.each([[true, 'připojeno'], [false, 'odpojeno'], [null, 'auto']])('plug %s reads "%s"', async (plugged, label) => {
    const root = await mount({ car: { plugged_in: plugged, soc_pct: null }, plan });
    expect(root.querySelector('.pill')!.textContent).toBe(label);
    expect(root.querySelector('.soc')).toBeNull();
  });

  it.each([
    [30, 80, '30 % teďcíl 80 %'],
    [80, 80, '80 % teďlimit nabíjení 80 %'],
    [30, null, '30 % teď'],
  ])('charge %s with target %s', async (soc, target, text) => {
    const root = await mount({ car: { plugged_in: true, soc_pct: soc }, plan: { ...plan, target_soc_pct: target } });
    expect(root.querySelector('.soc-labels')!.textContent).toBe(text);
    expect(root.querySelectorAll('.soc-target')).toHaveLength(target === null ? 0 : 1);
  });

  it.each([[12, 1], [24, 3], [48, 6], [49, 12]])('a strip of %s hours is labelled every %s h', async (hours, step) => {
    const root = await mount({ plan: { ...plan, timeline: slots(hours * 4) } });
    const labels = [...root.querySelectorAll('.hours span')].map((s) => s.textContent).filter(Boolean);
    expect(Number(labels[1])).toBe(step);
  });

  it.each([[true, 'yes'], [false, 'no'], [null, 'auto']])('precondition %s is shown as %s', async (value, shown) => {
    const root = await mount({ plan, days: [day('2026-11-16', value)] }, { selectedDate: '2026-11-16' });
    expect(root.querySelector<HTMLSelectElement>('#ev-pre')!.value).toBe(shown);
  });

  it('names today and tomorrow, then dates', async () => {
    const root = await mount({ plan, days: ['16', '17', '18'].map((d) => day(`2026-11-${d}`, null)) });
    expect([...root.querySelectorAll('.day .d')].map((d) => d.textContent)).toEqual(['Dnes', 'Zítra', 'St 18. 11.']);
  });
});

describe('wizardValues modes', () => {
  const discovery = { control_mode: 'none' as const, switch_inverted: true };
  const on = { control: true, heating: true };

  it('falls back to the wallbox and to heating in the cold', () => {
    expect(wizardValues({ ev_switch_entity: 'switch.a', ev_climate_entity: 'climate.a' }, discovery, on)).toEqual({
      ev_switch_entity: 'switch.a', ev_climate_entity: 'climate.a',
      ev_control_mode: 'wallbox', ev_switch_inverted: true, ev_climate_when: 'cold',
    });
  });

  it('a different switch drops the mode set for the old one', () => {
    const set = {
      ...discovery, control_mode: 'car' as const, current: { ev_switch_entity: 'switch.old' },
      current_settings: { ev_control_mode: 'wallbox', ev_switch_inverted: false },
    };
    expect(wizardValues({ ev_switch_entity: 'switch.new' }, set, on)).toMatchObject({ ev_control_mode: 'car', ev_switch_inverted: true });
    expect(wizardValues({ ev_switch_entity: 'switch.old' }, set, on)).toMatchObject({ ev_control_mode: 'wallbox', ev_switch_inverted: false });
  });
});

describe('car tab in the app shell', () => {
  it('is mounted only while open, and its refresh stops on leaving and on disconnect', async () => {
    const el = document.createElement('oig-app') as any;
    document.body.appendChild(el);
    Object.assign(el, { loading: false, error: null, enableEv: true, activeTab: 'ev' });
    await el.updateComplete;
    expect(el.visibleTabs.map((t: { id: string }) => t.id)).toContain('ev');
    expect(el.shadowRoot.querySelector('.tab-content.active oig-ev-tab')).not.toBeNull();
    expect(el.evRefreshTimer).not.toBeNull();

    el.activeTab = 'flow';
    await el.updateComplete;
    expect(el.shadowRoot.querySelector('oig-ev-tab')).toBeNull();
    expect(el.evRefreshTimer).toBeNull();

    el.activeTab = 'ev';
    await el.updateComplete;
    expect(el.evRefreshTimer).not.toBeNull();
    el.remove();
    expect(el.evRefreshTimer).toBeNull();

    el.enableEv = false;
    expect(el.visibleTabs.map((t: { id: string }) => t.id)).toEqual(['flow', 'pricing', 'boiler', 'settings']);
  });
});
