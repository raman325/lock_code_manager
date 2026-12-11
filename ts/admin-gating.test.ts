/* eslint-disable no-underscore-dangle, @typescript-eslint/no-explicit-any */
import { afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest';

import { HomeAssistant } from './ha_type_stubs';
import { createMockHassWithConnection } from './test/mock-hass';

/**
 * The backend serves a non-admin masked codes and refuses its writes
 * (unmanaged codes, slot conditions). The cards must not offer the controls
 * that would only fail: the reveal eye, unmanaged-slot editing, and adding or
 * removing a condition. An admin, and a hass with no user (the backend still
 * decides), keep them.
 */

type Card = HTMLElement & Record<string, any> & { hass: HomeAssistant };

function hassFor(isAdmin: boolean | undefined): HomeAssistant {
    const hass = createMockHassWithConnection();
    if (isAdmin !== undefined) hass.user = { is_admin: isAdmin };
    return hass;
}

/** Join all template strings, including nested templates' strings. */
function deepTemplateStrings(result: any): string {
    if (result === null || result === undefined) return '';
    if (typeof result === 'string') return result;
    if (Array.isArray(result)) return result.map(deepTemplateStrings).join('');
    if (typeof result !== 'object') return '';
    const own = (result.strings ?? []).join('');
    const nested = (result.values ?? []).map(deepTemplateStrings).join('');
    return own + nested;
}

let container: HTMLDivElement;

async function flush(): Promise<void> {
    await new Promise((r) => setTimeout(r, 0));
}

async function makeCard(tag: string, config: Record<string, unknown>, hass: HomeAssistant) {
    const card = document.createElement(tag) as Card;
    card.setConfig(config);
    card.hass = hass;
    container.appendChild(card);
    await flush();
    return card;
}

beforeAll(async () => {
    if (!customElements.get('lcm-slot')) await import('./slot-card');
    if (!customElements.get('lcm-lock-codes')) await import('./lock-codes-card');
});

beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
});

afterEach(() => {
    container.remove();
});

describe('subscriptions ask to reveal only for an admin', () => {
    const config = {
        code_display: 'unmasked',
        config_entry_id: 'abc',
        slot: 1,
        type: 'custom:lcm-slot'
    };

    it.each([
        [true, true],
        [undefined, true],
        [false, false]
    ])('is_admin=%s reveals=%s, even with code_display unmasked', async (isAdmin, reveals) => {
        const card = await makeCard('lcm-slot', config, hassFor(isAdmin));
        expect(card._shouldReveal()).toBe(reveals);
        const sent = (card.hass.connection.subscribeMessage as any).mock.calls[0][1];
        expect(sent.reveal).toBe(reveals);
    });
});

describe('slot card', () => {
    const config = { config_entry_id: 'abc', slot: 1, type: 'custom:lcm-slot' };
    const withCondition = {
        condition_entity: {
            condition_entity_id: 'calendar.vacation',
            domain: 'calendar',
            state: 'on'
        }
    };

    it('shows a non-admin the condition but not Add or Remove', async () => {
        const card = await makeCard('lcm-slot', config, hassFor(false));
        const body = deepTemplateStrings(card._renderConditionsBody(withCondition, true, false));
        expect(body).toContain('condition-block');
        expect(body).not.toContain('remove-link');
        expect(deepTemplateStrings(card._renderAddConditionButton())).not.toContain(
            'add-condition-btn'
        );
    });

    it('shows an admin Add and Remove', async () => {
        const card = await makeCard('lcm-slot', config, hassFor(true));
        const body = deepTemplateStrings(card._renderConditionsBody(withCondition, true, false));
        expect(body).toContain('remove-link');
        expect(deepTemplateStrings(card._renderAddConditionButton())).toContain(
            'add-condition-btn'
        );
    });

    it('does not reveal for a non-admin starting to edit the PIN', async () => {
        const card = await makeCard('lcm-slot', config, hassFor(false));
        card._startEditing('pin');
        expect(card._revealed).toBe(false);
        expect(card._editingField).toBe('pin');
    });

    it('reveals for an admin starting to edit the PIN', async () => {
        const card = await makeCard('lcm-slot', config, hassFor(true));
        card._startEditing('pin');
        expect(card._revealed).toBe(true);
    });
});

describe('lock codes card', () => {
    const config = {
        lock_entity_id: 'lock.test_1',
        type: 'custom:lcm-lock-codes'
    };
    const unmanaged = { code: '1234', managed: false, slot: 3 };

    it('gives a non-admin no reveal eye and no unmanaged-slot editing', async () => {
        const card = await makeCard('lcm-lock-codes', config, hassFor(false));
        const row = deepTemplateStrings(card._renderCodeSection(unmanaged, 'masked_with_reveal'));
        expect(row).not.toContain('lcm-reveal-button');
        expect(row).not.toContain('Click to edit');
    });

    it('gives an admin the reveal eye and unmanaged-slot editing', async () => {
        const card = await makeCard('lcm-lock-codes', config, hassFor(true));
        const tmpl = card._renderCodeSection(unmanaged, 'masked_with_reveal');
        const row = deepTemplateStrings(tmpl);
        expect(row).toContain('lcm-reveal-button');
        expect(JSON.stringify(tmpl.values)).toContain('Click to edit');
    });
});
