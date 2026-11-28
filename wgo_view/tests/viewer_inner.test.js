import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { setImmediate } from "node:timers";
import { runInNewContext } from "node:vm";

const source = readFileSync(
	new URL("../cgos_viewer/viewer_inner.js", import.meta.url),
	"utf8"
);

async function loadViewer(checked, sgf = "(;GM[1]FF[4]SZ[9];B[aa])") {
	const requests = [];
	const loaded = [];
	const timers = new Map();
	const checkbox =
		checked === null
			? null
			: {
					checked,
					addEventListener() {}
				};
	const bytes = new TextEncoder().encode(sgf);
	const buffer = new ArrayBuffer(4 + bytes.length);
	new DataView(buffer).setInt32(0, bytes.length, true);
	new Uint8Array(buffer, 4).set(bytes);
	class BasicPlayer {
		static layouts = {};
		constructor(element, options) {
			this.options = options;
		}
		loadSgf(value) {
			loaded.push(value);
			this.options.kifuLoaded({
				kifu: { info: { RE: value.includes("RE[B+R]") ? "B+R" : "?" } }
			});
		}
		updateDimensions() {}
	}
	const window = {
		setInterval(callback) {
			const id = timers.size + 1;
			timers.set(id, callback);
			return id;
		},
		clearInterval(id) {
			timers.delete(id);
		}
	};
	runInNewContext(source, {
		window,
		document: {
			querySelector: () => null,
			documentElement: { classList: { remove() {} } }
		},
		WGo: { BasicPlayer },
		TextDecoder,
		console,
		setTimeout() {},
		fetch: async (path) => {
			requests.push(path);
			return { ok: true, arrayBuffer: async () => buffer };
		}
	});
	const player = new window.cgos.WGoPlayer({}, "/games/1.sgf", checkbox);
	// Let both the fetch and arrayBuffer promises finish.
	await new Promise((resolve) => setImmediate(resolve));
	return { player, checkbox, requests, loaded, timers };
}

for (const checked of [false, true, null]) {
	test(`initial SGF loads once with update checkbox ${checked}`, async () => {
		const { requests, loaded, timers } = await loadViewer(checked);
		assert.deepEqual(requests, ["/games/1.bin"]);
		assert.deepEqual(loaded, ["(;GM[1]FF[4]SZ[9];B[aa])"]);
		assert.equal(timers.size, checked === false ? 0 : 1);
	});
}

test("finished game loads again when Firefox restores the unchecked state", async () => {
	const sgf = "(;GM[1]FF[4]SZ[9]RE[B+R];B[aa])";
	const first = await loadViewer(true, sgf);
	assert.equal(first.checkbox.checked, false);
	assert.equal(first.timers.size, 0);
	const reloaded = await loadViewer(first.checkbox.checked, sgf);
	assert.deepEqual(reloaded.loaded, [sgf]);
	assert.equal(reloaded.timers.size, 0);
	assert.equal(reloaded.checkbox.checked, false);
});
