"""One-shot: teach the renderer the Mosaic 0.1.14 saved-AIM manifest shape.

Mosaic 0.1.14 files an AIM's identity, its actions and its documentation
under `aim.manifest.*`; the AIM's own top level is nearly empty.  The
renderer sanitised the AIM against a flat field list that omitted
`manifest`, so every slot came out with no capabilities, no actions and
no label - the node appeared in the list and contributed nothing.

The container is kept and normalised from INSIDE it, never by keeping the
whole node.  Capability tags are read through one helper that accepts
both the API's list and a legacy comma-separated string.
"""
import io
import os
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(
    ROOT, "addon", "mosaic-addon", "agent-concierge", "renderer", "app.js")

HELPERS = '''  /* The capability tags of a thing, whatever shape they arrive in.
     The API publishes a LIST; a node may publish a comma-separated
     string. A client that calls .split() on a list throws, and a client
     that calls .join() on a string throws the other way - so both
     shapes are accepted here, in one place. */
  function capabilityList(value) {
    var out = [];
    function push(text) {
      if (typeof text !== 'string') return;
      text = text.trim().toLowerCase();
      if (!text || text.length > 60) return;
      if (out.indexOf(text) === -1) out.push(text);
    }
    if (Array.isArray(value)) {
      value.forEach(function (c) {
        if (typeof c === 'string') push(c);
        else if (c && typeof c === 'object') push(c.name || c.id || c.label || '');
      });
      return out;
    }
    if (typeof value === 'string') {
      value.split(',').forEach(push);
    }
    return out;
  }

  /* A credential that is ASSIGNED in free text is never kept. The WORD
     alone is not enough - a node whose manifest talks about licences or
     tokens is legitimate - so only an assignment is stripped. */
  var CREDENTIAL_ASSIGNMENT = /(api[_-]?key|secret|token|password|credential|private[_-]?key)\\s*[:=]\\s*\\S+/i;

  function sanitiseNode(node) {'''

SANITISE_AIM = '''  function sanitiseAim(aim, index) {
    if (!aim || typeof aim !== 'object') return null;

    /* The MANIFEST. Mosaic 0.1.14 files an AIM's identity, its actions
       and its documentation under `aim.manifest.*`, and the AIM's own
       top level is nearly empty - so the container is kept, normalised
       from INSIDE it rather than by keeping the whole node. The server
       normalises from it too; a sanitiser that drops the container
       leaves a slot with no capabilities, no actions and no label, and
       the node then appears in the list while contributing nothing. */
    var manifest = null;
    var rawManifest = aim.manifest;
    if (rawManifest && typeof rawManifest === 'object' && !Array.isArray(rawManifest)) {
      var man = {};
      if (typeof rawManifest.name === 'string' && rawManifest.name.trim()) {
        man.name = rawManifest.name.trim().slice(0, 160);
      }
      if (typeof rawManifest.short_name === 'string' && rawManifest.short_name.trim()) {
        man.short_name = rawManifest.short_name.trim().slice(0, 160);
      }
      var manCaps = capabilityList(rawManifest.capabilities || rawManifest.tags
                                   || rawManifest.features);
      if (manCaps.length) man.capabilities = manCaps;
      var manEndpoints = [];
      if (Array.isArray(rawManifest.endpoints)) {
        rawManifest.endpoints.forEach(function (ep) {
          if (!ep || typeof ep !== 'object') return;
          var uri = '';
          if (typeof ep.uri === 'string') uri = ep.uri.trim();
          else if (typeof ep.path === 'string') uri = ep.path.trim();
          else if (typeof ep.action === 'string') uri = ep.action.trim();
          if (!uri) return;
          if (CREDENTIAL_ASSIGNMENT.test(uri)) return;
          var item = { uri: uri.slice(0, 200) };
          if (Array.isArray(ep.methods)) {
            item.methods = ep.methods.slice(0, 8).map(function (m) {
              return String(m).slice(0, 40);
            });
          } else if (typeof ep.methods === 'string') {
            item.methods = [ep.methods.slice(0, 40)];
          }
          if (typeof ep.documentation === 'string' && ep.documentation.trim()
              && !CREDENTIAL_ASSIGNMENT.test(ep.documentation)) {
            item.documentation = ep.documentation.trim().slice(0, 400);
          }
          manEndpoints.push(item);
        });
      }
      if (manEndpoints.length) man.endpoints = manEndpoints;
      var manCost = sanitiseCost(rawManifest.uri_cost || rawManifest.cost);
      if (manCost) man.uri_cost = manCost;
      if (man.name || man.short_name || man.capabilities || man.endpoints) {
        manifest = man;
      }
    }

    var slot = aim.slot;
    if (typeof slot !== 'number') {
      slot = (typeof aim.index === 'number') ? aim.index : index;
    }
    var label = '';
    if (manifest && manifest.name) {
      label = manifest.name;
    } else if (manifest && manifest.short_name) {
      label = manifest.short_name;
    } else {
      ['name', 'label', 'title', 'description'].some(function (k) {
        if (typeof aim[k] === 'string' && aim[k].trim()) {
          label = aim[k].trim().slice(0, 160);
          return true;
        }
        return false;
      });
    }

    var caps = capabilityList(aim.capabilities);
    if (manifest && manifest.capabilities) {
      manifest.capabilities.forEach(function (c) {
        if (caps.indexOf(c) === -1) caps.push(c);
      });
    }

    // The ACTION paths a slot answers on. They are what a request is
    // matched against, so they are kept - but never a path that looks
    // like a credential.
    var actions = [];
    function addAction(text) {
      if (typeof text !== 'string') return;
      text = text.trim();
      if (!text || text.length > 200) return;
      if (/licen|secret|password|credential|api[_-]?key|bearer/i.test(text)) return;
      if (actions.indexOf(text) === -1) actions.push(text);
    }
    var rawActions = aim.actions || aim.action_paths || aim.endpoints || aim.uri;
    if (Array.isArray(rawActions)) {
      rawActions.forEach(function (a) {
        if (typeof a === 'string') addAction(a);
        else if (a && typeof a === 'object') addAction(a.uri || a.path || a.action);
      });
    } else if (rawActions && typeof rawActions === 'object') {
      Object.keys(rawActions).forEach(function (k) {
        if (/licen|secret|password|credential|api[_-]?key|bearer/i.test(k)) return;
        if (actions.indexOf(k) === -1) actions.push(k.slice(0, 200));
      });
    }
    if (manifest && manifest.endpoints) {
      manifest.endpoints.forEach(function (ep) { addAction(ep.uri); });
    }

    // The COST the node itself advertises. The shape varies, so it is
    // passed through as the node published it and the API reads it.
    var cost = sanitiseCost(aim.uri_cost || aim.cost);
    if (!cost && manifest) cost = manifest.uri_cost;

    var out = { slot: slot, capabilities: caps, actions: actions };
    if (label) out.label = label;
    if (cost) out.uri_cost = cost;
    if (manifest) out.manifest = manifest;
    if (!caps.length && !actions.length && !label) return null;
    return out;
  }

  /* The COST a node publishes, reduced to amount and currency. */
  function sanitiseCost(rawCost) {
    if (!rawCost || typeof rawCost !== 'object') return null;
    var cost = {};
    Object.keys(rawCost).forEach(function (uri) {
      var entry = rawCost[uri];
      if (!entry || typeof entry !== 'object') return;
      var clean = {};
      Object.keys(entry).forEach(function (cur) {
        var v = entry[cur];
        if (v && typeof v === 'object') {
          var amount = v.fixed;
          if (amount === undefined || amount === null) amount = v.estimated_cost;
          if (typeof amount === 'number') {
            clean[cur] = {
              fixed: amount,
              estimated_cost: v.estimated_cost,
              currency: v.currency
            };
          }
        }
      });
      if (Object.keys(clean).length) cost[uri] = clean;
    });
    return Object.keys(cost).length ? cost : null;
  }

'''

OLD_SAVED = """    if (saved.info && typeof saved.info === 'object') {
      if (saved.info.aim && typeof saved.info.aim === 'object') {
        add(saved.info.aim.aims);
      }
      add(saved.info.aims);
    }
    add(saved.aims);"""

NEW_SAVED = """    if (saved.info && typeof saved.info === 'object') {
      if (saved.info.aim && typeof saved.info.aim === 'object') {
        add(saved.info.aim.aims);
      }
      add(saved.info.aims);
    }
    add(saved.aims);
    // Mosaic 0.1.14 files a saved AIM under the licence it belongs to,
    // and the map may be handed over WHOLE rather than looked up by
    // licence. Both shapes are read, so a node is described whichever
    // way its saved AIM arrives.
    Object.keys(saved).forEach(function (k) {
      var entry = saved[k];
      if (!entry || typeof entry !== 'object') return;
      add(entry.aims);
      if (entry.info && typeof entry.info === 'object'
          && entry.info.aim && typeof entry.info.aim === 'object') {
        add(entry.info.aim.aims);
      }
    });"""

CAPABILITY_REPS = [
    ("['Capabilities', (intent.capabilities || []).join(', ') || '-'],",
     "['Capabilities', capabilityList(intent.capabilities).join(', ') || '-'],"),
    ("var aCaps = a.capabilities || [];",
     "var aCaps = capabilityList(a.capabilities);"),
    ("'Capabilities: ' + (a.capabilities || []).join(', ')",
     "'Capabilities: ' + capabilityList(a.capabilities).join(', ')"),
    ("var caps = s.capabilities || [];",
     "var caps = capabilityList(s.capabilities);"),
]


def main():
    src = io.open(PATH, encoding="utf-8").read()
    original = src

    if "function capabilityList(" not in src:
        anchor = "  function sanitiseNode(node) {"
        assert anchor in src
        src = src.replace(anchor, HELPERS, 1)

        start = src.index("  function sanitiseAim(aim, index) {")
        end = src.index("  /* The AIM manifests Mosaic has saved for a node.", start)
        src = src[:start] + SANITISE_AIM + src[end:]

    if "handed over WHOLE rather than looked up by" not in src:
        assert OLD_SAVED in src
        src = src.replace(OLD_SAVED, NEW_SAVED, 1)

    for old, new in CAPABILITY_REPS:
        if old in src:
            src = src.replace(old, new)

    assert src != original, "renderer already patched?"
    io.open(PATH, "w", encoding="utf-8", newline="\n").write(src)
    print("renderer patched, bytes", len(src))
    proc = subprocess.run(["node", "--check", PATH],
                          capture_output=True, text=True)
    print("node --check rc", proc.returncode)
    if proc.returncode:
        print(proc.stdout[-2000:])
        print(proc.stderr[-2000:])
        raise SystemExit(1)


if __name__ == "__main__":
    main()
