import { describe, expect, it } from 'vitest';
import { evHeadline, type EvData } from '../../src/data/ev-data';

const base: EvData = { enabled: true, issue: null, plan: null };

describe('evHeadline with a SoC the car did not report', () => {
  it('says the charge is planned from the wallbox when the SoC is assumed', () => {
    const headline = evHeadline({ ...base, soc_source: 'assumed_empty' });
    expect(headline.detail).toContain('nehlásí stav baterie');
    expect(headline.detail).toContain('do plna');
  });

  it('adds nothing when the car reports its SoC', () => {
    const plain = evHeadline(base);
    expect(evHeadline({ ...base, soc_source: 'car' })).toEqual(plain);
  });
});
