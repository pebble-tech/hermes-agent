/**
 * Inbound messages waiting for the gateway adapter's next GET /messages.
 *
 * Baileys acknowledges a message to WhatsApp on receipt, so nothing here is ever sent again. A message
 * therefore leaves the queue only when the adapter acknowledges the response that carried it (`ack`, the
 * `id` of that response's `poll_receipt`), and one that cannot be delivered is counted, never dropped in
 * silence. A count is reported until its response is acknowledged too, so a polling adapter sees it once.
 *
 * Delivery is at least once: when an acknowledgement is lost and another adapter polls, it gets that
 * response again.
 */

// Hours of a busy account while no adapter polls. An event is text and file paths (media is on disk).
export const INBOUND_QUEUE_MAX = 5000;

export function createInboundQueue({ max = INBOUND_QUEUE_MAX } = {}) {
  const events = [];
  let dropped = 0; // evicted by the bound, never delivered
  let unread = 0; // failed before they became an event
  let reading = 0; // received, not an event yet
  // The last response: how many of the queue's first events it carried, how many of those the bound
  // evicted since, and the counts it reported. Its id is unlike any an earlier bridge process gave out.
  let served = null;
  let lastId = Date.now();

  function push(event) {
    events.push(event);
    if (events.length <= max) return;
    events.shift();
    if (served?.count > 0) {
      served.count -= 1;
      served.evicted += 1; // delivered or lost: the next ack tells
    } else {
      dropped += 1;
    }
  }

  /** The waiting events plus one `poll_receipt`, after forgetting what `ack` confirms. With `final` the
   * bridge is about to stop, so messages still being read count as unread. */
  function poll(ack, { final = false } = {}) {
    if (served && String(served.id) === String(ack)) {
      events.splice(0, served.count);
      dropped -= served.dropped;
      unread -= served.unread;
    } else if (served) {
      dropped += served.evicted;
    }
    lastId += 1;
    served = { id: lastId, count: events.length, evicted: 0, dropped, unread };
    return [...events, { event: 'poll_receipt', id: lastId, dropped, unread: unread + (final ? reading : 0) }];
  }

  /** Read messages one by one: one that throws is counted and does not take the others with it. */
  async function readEach(messages, read) {
    reading += messages.length;
    for (const message of messages) {
      try {
        await read(message);
      } catch (err) {
        unread += 1;
        console.error(`[bridge] could not read an inbound message: ${err?.name || 'Error'}`);
      } finally {
        reading -= 1;
      }
    }
  }

  /** Wait for the messages being read, at most `timeoutMs`. */
  async function settle(timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    while (reading > 0 && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 20));
  }

  return { push, poll, readEach, settle, size: () => events.length };
}
