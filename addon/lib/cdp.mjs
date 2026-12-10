/**
 * A minimal Chrome DevTools Protocol client for the Mosaic verification
 * scripts.
 *
 * Node 22+ ships a global WebSocket, so there is no `ws` dependency.
 *
 * The client is deliberately tiny: Mosaic's needs are to find the renderer
 * target, evaluate expressions in it, and close the app gracefully at the
 * end - which is what `Browser.close` does (a force-kill would leave the
 * MCP child's runtime record behind, and would need the host to allow a
 * process kill it may refuse).
 */
import { setTimeout as delay } from 'node:timers/promises';

export class Cdp {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    ws.addEventListener('message', (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message));
        else resolve(msg.result);
      }
    });
  }

  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error(`${method} timed out`));
        }
      }, 60000);
    });
  }

  /**
   * Evaluate an expression in the page and return its value.
   *
   * TWO SHAPES ARE SUPPORTED, and the difference matters.
   *
   * A STATEMENT BODY - "const x = 1; return { x };" - cannot be evaluated
   * as a script, because `return` outside a function is a syntax error.
   * It has to be wrapped in a function.
   *
   * A BARE EXPRESSION - "(async () => { ... })()" - must NOT be wrapped
   * the same way. Wrapping it in "(async () => { EXPR })()" turns the
   * value into a discarded expression statement, and the caller gets
   * `undefined` back while the page is working perfectly. That is how
   * the node-registry probe came to report `undefined` and look like a
   * missing permission when the permission was granted.
   *
   * So the script is evaluated AS GIVEN first - CDP returns the
   * completion value, and `awaitPromise` resolves a returned promise -
   * and only a genuine SYNTAX error falls back to the function-wrapped
   * form. A runtime error is reported as itself and never retried.
   */
  async eval(expression) {
    const run = async (payload) => {
      const r = await this.send('Runtime.evaluate', {
        expression: payload,
        awaitPromise: true,
        returnByValue: true,
      });
      return r;
    };

    let r = await run(expression);
    if (r.exceptionDetails) {
      const description = r.exceptionDetails.exception?.description
        || r.exceptionDetails.text || '';
      const isSyntax = /SyntaxError|Illegal return statement/i.test(description);
      if (!isSyntax) {
        throw new Error(description || 'evaluation failed');
      }
      // The body needed a function around it.
      r = await run(`(async () => { ${expression} })()`);
      if (r.exceptionDetails) {
        const d = r.exceptionDetails;
        throw new Error(d.exception?.description || d.text || 'evaluation failed');
      }
    }
    return r.result?.value;
  }

  close() {
    try {
      this.ws.close();
    } catch {
      /* already gone */
    }
  }
}

/** Connect to a CDP WebSocket endpoint. */
export async function connect(wsUrl) {
  const ws = new WebSocket(wsUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener('open', resolve, { once: true });
    ws.addEventListener('error', reject, { once: true });
  });
  return new Cdp(ws);
}

/**
 * Wait for a page target whose URL matches `pattern`.
 *
 * `filter` receives the target object and returns a boolean, so callers can
 * match on more than the URL - the add-on webview and the main window are
 * both `type: "page"`.
 */
export async function findTarget(port, filter, { attempts = 90, delayMs = 1000 } = {}) {
  for (let i = 0; i < attempts; i += 1) {
    try {
      const r = await fetch(`http://127.0.0.1:${port}/json/list`);
      const list = await r.json();
      const hit = list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl && filter(t));
      if (hit) return hit;
    } catch {
      /* the port is not up yet */
    }
    await delay(delayMs);
  }
  throw new Error(`no matching CDP target on port ${port} after ${attempts}s`);
}

/** Is a CDP port still answering? */
export async function portOpen(port, timeoutMs = 2000) {
  try {
    await fetch(`http://127.0.0.1:${port}/json/list`, {
      signal: AbortSignal.timeout(timeoutMs),
    });
    return true;
  } catch {
    return false;
  }
}
