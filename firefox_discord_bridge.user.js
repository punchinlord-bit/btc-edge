// ==UserScript==
// @name         Firefox Discord Bridge - DUNECALLS Whale Signals (PASSIVE)
// @namespace    http://tampermonkey.net/
// @version      2.4.0
// @description  PASSIVE, zero-ping relay: observe #knights-calls, WAIT 200ms for Discord to finish painting the rich embed, then forward the COMPLETE message to the local bridge. NEVER calls discord.com/api. Waiting for the render is what stops truncated captures (missing the Market KXBTC15M-… footer).
// @author       BTC-Edge
// @match        https://discord.com/channels/1561726909103079455/1561735559616012338*
// @match        https://discord.com/channels/1561726909103079455/1561735555895656494*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @connect      localhost
// @noframes
// @run-at       document-idle
// ==/UserScript==

/*
 * SAFETY CONTRACT (do not remove):
 *   This userscript makes ZERO requests to discord.com/api/*. Pinging the Discord
 *   API from a script is what got the previous account suspended. The ONLY outbound
 *   traffic is to http://127.0.0.1:4555 (the local BTC-Edge bridge) via
 *   GM_xmlhttpRequest. It reads messages Discord ALREADY rendered in the open tab —
 *   no fetch(), no XMLHttpRequest, no token use, and it opens NO WebSocket of its
 *   own (it only observes the page's existing socket, which is inert anyway).
 *
 *   New calls only: any message older than MAX_AGE_MS (120s) or older than the tab
 *   start is ignored, so refreshing the Discord tab never replays old whale calls.
 *
 *   LATENCY (v2.3): the DOM MutationObserver is the PRIMARY capture path. Discord's
 *   gateway socket uses binary ``zlib-stream`` compression, so the MESSAGE_CREATE
 *   hook can never read a JSON frame — the rendered DOM is what we trust.
 *     1. a MutationObserver on the message list that waits RENDER_SETTLE_MS (200ms)
 *        for React to finish painting the rich embed fields before extracting,
 *     2. a slow 5s fallback sweep for a row Discord re-rendered in place with no
 *        append event (the old 100ms sweep was the first thing Firefox throttled).
 *   Waiting for the paint is what stops TRUNCATED captures — an immediate read
 *   grabbed "…the King's 70-75,¢ entry" with no Market KXBTC15M-… footer, so the
 *   parser saw no ticker and silently dropped a real call. Extraction still makes
 *   zero discord.com requests of its own. The /health liveness ping stays throttled
 *   to 30s so the bridge is never flooded.
 */

(function () {
    'use strict';

    // --- Local bridge endpoints (localhost only; never discord.com) -----------
    const BRIDGE_BASE = 'http://127.0.0.1:4555';
    const INGEST_URL = BRIDGE_BASE + '/discord-signal';   // alias /ingest on server
    const HEALTH_URL = BRIDGE_BASE + '/health';

    // --- Channel identity (must match the Python allow-list) ------------------
    const GUILD_ID = '1561726909103079455';
    const CHANNEL_ID = '1561735559616012338';

    // --- "New calls only" gate ------------------------------------------------
    const MAX_AGE_MS = 120 * 1000;             // ignore anything older than 120s
    const TAB_START_MS = Date.now();           // nothing from before this tab loaded

    // FALLBACK DOM sweep. The MutationObserver (with its 200ms embed settle) is the
    // PRIMARY capture path; this slow sweep only catches a row Discord re-rendered
    // in place with no append event. The old 100ms tick was pointless overhead AND
    // the first thing Firefox throttles in a background tab — which is exactly what
    // stalled whale calls for minutes and got them rejected stale.
    const FALLBACK_SWEEP_MS = 5 * 1000;
    // Network liveness is throttled hard. Pinging /health on every tick would be
    // pure noise against the local bridge, so the tick only actually issues a
    // request once per NETWORK_HEARTBEAT_MS.
    const NETWORK_HEARTBEAT_MS = 30 * 1000;
    const DEBOUNCE_MS = 120;                   // coalesce rapid DOM mutations

    // EMBED RENDER SETTLE. Discord mounts the `chat-messages-*` row BEFORE React
    // paints the rich embed fields (Entry / Closes / Filled / Market KXBTC15M-…).
    // Extracting on mount captured a TRUNCATED card — "…the King's 70-75,¢ entry"
    // with no Market footer — so the parser saw no ticker and dropped a real call.
    // Every capture now waits for the DOM to stop changing before it reads.
    const RENDER_SETTLE_MS = 200;

    const seenIds = new Set();
    const pending = new Map();
    // message_id -> { timer, wrapper }. ONE settle timer per message, re-armed on
    // every further mutation of that row, so the 200ms clock only expires once the
    // embed has finished rendering.
    const pendingRender = new Map();
    let heartbeatOk = false;
    let ticks = 0;
    let lastTickMs = Date.now();
    let lastPingMs = 0;

    // ---------------------------------------------------------------------------
    // Snowflake helpers — recover a message's creation time from its id so we can
    // reject stale/replayed DOM rows without trusting the browser clock alone.
    // ---------------------------------------------------------------------------
    const DISCORD_EPOCH_MS = 1420070400000;

    function snowflakeTsMs(id) {
        try {
            const n = BigInt(String(id));
            if (n <= 0n) return null;
            return Number(n >> 22n) + DISCORD_EPOCH_MS;
        } catch (e) {
            return null;
        }
    }

    function isStale(id, fallbackTsMs) {
        const created = snowflakeTsMs(id) !== null ? snowflakeTsMs(id) : (fallbackTsMs || null);
        if (created === null) return false; // unknown -> let the server decide
        const cutoff = Math.max(TAB_START_MS, Date.now() - MAX_AGE_MS);
        return created < cutoff;
    }


    // ---------------------------------------------------------------------------
    // DOM extraction — read what Discord already painted. No network.
    // ---------------------------------------------------------------------------
    function extractMessageId(el) {
        if (!el) return null;
        let node = el;
        for (let i = 0; i < 12 && node; i++) {
            const direct = node.getAttribute && node.getAttribute('data-message-id');
            if (direct) return direct;
            const domId = node.id || '';
            if (domId.startsWith('chat-messages-')) {
                const tail = domId.split('-').pop();
                if (tail && /^\d+$/.test(tail)) return tail;
            }
            const itemId = node.getAttribute && node.getAttribute('data-list-item-id');
            if (itemId) {
                const m = itemId.match(/(\d+)$/);
                if (m) return m[1];
            }
            node = node.parentElement;
        }
        return null;
    }

    function extractAuthor(el) {
        let node = el;
        for (let i = 0; i < 12 && node; i++) {
            const authorEl = node.querySelector &&
                node.querySelector('[class*="username"], [class*="author"]');
            if (authorEl && authorEl.textContent) return authorEl.textContent.trim();
            node = node.parentElement;
        }
        return 'unknown';
    }

    function extractEmbeds(wrapper) {
        const embeds = [];
        if (!wrapper || !wrapper.querySelectorAll) return embeds;
        wrapper.querySelectorAll('[class*="embed"]').forEach(function (embedEl) {
            const title = embedEl.querySelector('[class*="embedTitle"]');
            const desc = embedEl.querySelector('[class*="embedDescription"]');
            const link = embedEl.querySelector('a');
            const footer = embedEl.querySelector('[class*="embedFooter"]');
            // v2.4.0: capture the rich embed FIELD rows (name/value) so the
            // server can parse Entry / Closes / Filled / Market fields.
            const fields = [];
            embedEl.querySelectorAll('[class*="embedField"]').forEach(function (f) {
                const name = f.querySelector('[class*="embedFieldName"], [class*="fieldName"]');
                const val = f.querySelector('[class*="embedFieldValue"], [class*="fieldValue"]');
                if (name || val) fields.push({
                    name: name ? name.textContent || '' : '',
                    value: val ? val.textContent || '' : ''
                });
            });
            const data = {
                title: title ? title.textContent || '' : '',
                description: desc ? desc.textContent || '' : '',
                fields: fields,
                url: link ? link.href || '' : '',
                footer: footer ? footer.textContent || '' : ''
            };
            if (data.title || data.description || data.fields.length || data.url) embeds.push(data);
        });
        return embeds;
    }

    function buildPayload(contentEl) {
        const msgId = extractMessageId(contentEl);
        if (!msgId) return null;
        const wrapper = contentEl.closest('[id^="chat-messages-"]') ||
                        contentEl.closest('[class*="messageWrapper"]') ||
                        contentEl.parentElement;
        const text = (contentEl.textContent || '').trim();
        if (!text) return null;
        // v2.4.0: flatten the rich embed (title/description/fields/footer) into
        // ``content`` so the server reliably extracts the Market KXBTC15M-...
        // footer from the body, the fields, or the footer — whichever Discord
        // paints first.
        const embeds = extractEmbeds(wrapper);
        const flattened = [];
        if (text) flattened.push(text);
        embeds.forEach(function (e) {
            if (e.title) flattened.push(e.title);
            if (e.description) flattened.push(e.description);
            (e.fields || []).forEach(function (f) {
                flattened.push((f.name ? f.name + ': ' : '') + (f.value || ''));
            });
            if (e.footer) flattened.push(e.footer);
        });
        const ts = snowflakeTsMs(msgId);
        return {
            message_id: msgId,
            guild_id: GUILD_ID,
            channel_id: CHANNEL_ID,
            author: extractAuthor(contentEl),
            content: flattened.join('\n').trim(),
            embeds: embeds,
            message_ts: ts,           // ms epoch derived from the snowflake
            ts: Date.now()            // browser-side capture time
        };
    }

    // ---------------------------------------------------------------------------
    // Local-only transport (GM_xmlhttpRequest to 127.0.0.1:4555 — never discord.com)
    // ---------------------------------------------------------------------------
    function sendToBridge(data) {
        GM_xmlhttpRequest({
            method: 'POST',
            url: INGEST_URL,
            headers: { 'Content-Type': 'application/json' },
            data: JSON.stringify(data),
            timeout: 8000,
            onload: function (r) {
                if (r.status === 200) {
                    console.log('[DiscordBridge] forwarded', data.message_id, '->', r.responseText);
                } else {
                    console.warn('[DiscordBridge] bridge rejected', data.message_id, ':', r.status, r.responseText);
                }
            },
            ontimeout: function () { console.warn('[DiscordBridge] timeout for', data.message_id); },
            onerror: function (err) { console.error('[DiscordBridge] bridge unreachable:', err); }
        });
    }

    function debounceSend(data) {
        const msgId = data.message_id;
        if (pending.has(msgId)) clearTimeout(pending.get(msgId));
        pending.set(msgId, setTimeout(function () {
            sendToBridge(data);
            pending.delete(msgId);
        }, DEBOUNCE_MS));
    }

    function sendHeartbeat() {
        GM_xmlhttpRequest({
            method: 'GET',
            url: HEALTH_URL,
            timeout: 5000,
            onload: function (r) {
                heartbeatOk = r.status === 200;
                if (heartbeatOk) {
                    console.log('[DiscordBridge] heartbeat OK -> bridge connected');
                } else {
                    console.warn('[DiscordBridge] heartbeat non-200:', r.status);
                }
            },
            onerror: function () { heartbeatOk = false; }
        });
    }

    // ---------------------------------------------------------------------------
    // ONE deduped dispatcher. Every capture path (the settle-aware MutationObserver,
    // the fallback sweep, the inert gateway hook) funnels through here, so the SAME
    // snowflake id can never be POSTed twice whichever path saw it first — and the
    // settle timer guarantees that one send carries the FULLY RENDERED text.
    // There is deliberately NO retry queue: re-sending a call whose POST actually
    // reached the bridge but whose reply timed out could double-fire a live whale
    // order. A dropped call is recoverable; a duplicated one is real money.
    // ---------------------------------------------------------------------------
    function dispatch(payload) {
        if (!payload || !payload.message_id) return;
        if (seenIds.has(payload.message_id)) return;
        seenIds.add(payload.message_id);
        if (isStale(payload.message_id, payload.message_ts)) {
            console.log('[DiscordBridge] skipping stale message', payload.message_id);
            return;
        }
        debounceSend(payload);
    }

    // ---------------------------------------------------------------------------
    // GATEWAY HOOK — retained, but INERT.
    //
    // Discord's gateway socket negotiates ``zlib-stream`` BINARY compression, so a
    // MESSAGE_CREATE payload arrives as a compressed ArrayBuffer and never as a JSON
    // string. The ``typeof ev.data !== 'string'`` guard below therefore drops every
    // frame and this path contributes nothing: the rendered DOM (MutationObserver +
    // 200ms settle) is the real capture path. Kept only so a future binary inflate
    // could be slotted in here without rewiring. It still opens NO connection of its
    // own and makes NO discord.com request.
    // ---------------------------------------------------------------------------
    const NativeWebSocket = window.WebSocket;

    function payloadFromGateway(d) {
        if (!d || !d.id || !d.channel_id) return null;
        if (String(d.channel_id) !== CHANNEL_ID) return null;
        const parts = [];
        if (d.content) parts.push(d.content);
        (d.embeds || []).forEach(function (e) {
            if (!e) return;
            if (e.title) parts.push(e.title);
            if (e.description) parts.push(e.description);
            if (e.footer && e.footer.text) parts.push(e.footer.text);
        });
        const text = parts.join('\n').trim();
        if (!text) return null;
        const author = d.author && (d.author.global_name || d.author.username);
        return {
            message_id: String(d.id),
            guild_id: String(d.guild_id || GUILD_ID),
            channel_id: String(d.channel_id),
            author: author || 'unknown',
            content: text,
            embeds: d.embeds || [],
            message_ts: snowflakeTsMs(d.id),
            ts: Date.now()
        };
    }

    function hookGatewaySocket(sock) {
        if (!sock || sock.__duneHooked) return;
        sock.__duneHooked = true;
        sock.addEventListener('message', function (ev) {
            try {
                if (typeof ev.data !== 'string') return;
                const frame = JSON.parse(ev.data);
                if (frame.t !== 'MESSAGE_CREATE') return;
                dispatch(payloadFromGateway(frame.d));
            } catch (e) { /* non-JSON / partial frame — ignore */ }
        });
    }

    function installWebSocketHook() {
        if (typeof NativeWebSocket !== 'function') return;
        function WrappedWebSocket(url, protocols) {
            const sock = protocols === undefined
                ? new NativeWebSocket(url)
                : new NativeWebSocket(url, protocols);
            hookGatewaySocket(sock);
            return sock;
        }
        WrappedWebSocket.prototype = NativeWebSocket.prototype;
        try { Object.setPrototypeOf(WrappedWebSocket, NativeWebSocket); } catch (e) { /* cosmetic */ }
        window.WebSocket = WrappedWebSocket;
        console.log('[DiscordBridge] gateway WebSocket hook installed');
    }

    function sweepNewMessages() {
        document.querySelectorAll('[id^="chat-messages-"]').forEach(function (wrapper) {
            const contentEl = wrapper.querySelector('[class*="messageContent"], [id^="message-content-"]') || wrapper;
            dispatch(buildPayload(contentEl));
        });
    }

    function heartbeatTick() {
        ticks += 1;
        lastTickMs = Date.now();
        try {
            sweepNewMessages();
        } catch (e) {
            console.error('[DiscordBridge] heartbeat sweep failed:', e);
        }
        const now = Date.now();
        if (now - lastPingMs >= NETWORK_HEARTBEAT_MS) {
            lastPingMs = now;
            sendHeartbeat();
        }
    }


    // ---------------------------------------------------------------------------
    // Passive observer — only NEW rows appended after this tab loaded are sent.
    // ---------------------------------------------------------------------------
    function seedExisting() {
        document.querySelectorAll('[id^="chat-messages-"]').forEach(function (el) {
            const id = extractMessageId(el);
            if (id) seenIds.add(id);
        });
        console.log('[DiscordBridge] seeded', seenIds.size, 'pre-existing message ids (ignored)');
    }

    // ---------------------------------------------------------------------------
    // SETTLE, THEN EXTRACT.
    //
    // A newly mounted `chat-messages-*` row is only PARTIALLY rendered: React paints
    // the author line first and the rich embed fields (Entry / Closes / Filled /
    // Market KXBTC15M-…) a few frames later. Extracting immediately produced
    // truncated captures, so the parser saw no ticker and silently dropped a real
    // call.
    //
    // Each message gets ONE settle timer, re-armed on every further mutation of that
    // row. The 200ms clock therefore only expires after the DOM stops changing —
    // i.e. once the embed is fully painted. `dispatch` still owns the snowflake
    // dedupe, so each message id is sent strictly once with the COMPLETE text.
    // ---------------------------------------------------------------------------
    function scheduleCapture(wrapper, mid) {
        if (!wrapper) return;
        const key = mid ? String(mid) : '';
        if (key) {
            const prev = pendingRender.get(key);
            if (prev) clearTimeout(prev.timer);
        }
        const entry = { wrapper: wrapper, timer: 0 };
        entry.timer = setTimeout(function () {
            if (key) pendingRender.delete(key);
            // Re-read the row by id: React can swap the node out mid-render, and a
            // detached wrapper would extract nothing.
            let target = entry.wrapper;
            if (key) {
                const fresh = document.querySelector('[data-message-id="' + key + '"]') ||
                              document.getElementById('chat-messages-' + key);
                if (fresh) target = fresh;
            }
            if (!target || !target.querySelector) return;
            const contentEl = target.querySelector('[class*="messageContent"], [id^="message-content-"]') || target;
            dispatch(buildPayload(contentEl));
        }, RENDER_SETTLE_MS);
        if (key) pendingRender.set(key, entry);
    }

    function handleNode(node) {
        if (!node || node.nodeType !== 1) return;
        const candidates = [];
        if (node.matches && node.matches('[id^="chat-messages-"]')) candidates.push(node);
        if (node.querySelectorAll) {
            node.querySelectorAll('[id^="chat-messages-"]').forEach(function (el) {
                candidates.push(el);
            });
        }
        candidates.forEach(function (wrapper) {
            scheduleCapture(wrapper, extractMessageId(wrapper));
        });
    }

    const observer = new MutationObserver(function (mutations) {
        for (const mutation of mutations) {
            for (const node of mutation.addedNodes) handleNode(node);
            // A row that is ALREADY mounted keeps mutating while React paints its
            // embed, so re-arm the settle timer for the enclosing row. This is the
            // path that turns a truncated capture into a complete one.
            const target = mutation.target;
            if (target && target.nodeType === 1 && target.closest) {
                const row = target.closest('[id^="chat-messages-"]');
                if (row) scheduleCapture(row, extractMessageId(row));
            }
        }
    });

    observer.observe(document.body, { childList: true, subtree: true });
    seedExisting();
    setTimeout(seedExisting, 1500);

    // Event-driven first: hook the gateway socket (instant MESSAGE_CREATE) BEFORE
    // the fallback sweep starts, so a call arriving during startup is never missed.
    installWebSocketHook();

    // Fallback sweep only. 5s, not 100ms — Firefox throttles background timers, so
    // a fast interval was both useless and harmful. Network liveness is throttled
    // inside heartbeatTick.
    setInterval(heartbeatTick, FALLBACK_SWEEP_MS);
    setTimeout(heartbeatTick, 3000);

    // Expose a tiny debug handle (no network side effects).
    window.__discordBridge = {
        channel: CHANNEL_ID,
        guild: GUILD_ID,
        seen: seenIds,
        heartbeatOk: function () { return heartbeatOk; },
        fallbackSweepMs: FALLBACK_SWEEP_MS,
        renderSettleMs: RENDER_SETTLE_MS,
        pendingRenders: function () { return pendingRender.size; },
        wsHooked: function () { return window.WebSocket !== NativeWebSocket; },
        ticks: function () { return ticks; },
        lastTickAgoMs: function () { return Date.now() - lastTickMs; },
        staleMs: MAX_AGE_MS
    };

    console.log('[DiscordBridge v2.3] PASSIVE mode watching channel', CHANNEL_ID,
                '(no Discord API calls; forwarding only to', BRIDGE_BASE + ')',
                '- MutationObserver with', RENDER_SETTLE_MS + 'ms embed settle + 5s fallback sweep');
})();

