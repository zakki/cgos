import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

// Exercise the browser functions without loading the canvas/player UI.
function loadAnalysis() {
	const warnings = [];
	const context = {
		WGo: { B: 1, W: -1 },
		CommentBox: function () {},
		console: { warn: (...args) => warnings.push(args) }
	};
	function load(file, start, end) {
		const source = readFileSync(new URL(`../wgo/${file}`, import.meta.url), "utf8");
		const begin = source.indexOf(start);
		assert.notEqual(begin, -1);
		const finish = end ? source.indexOf(end, begin) : source.length;
		assert.notEqual(finish, -1);
		runInNewContext(source.slice(begin, finish), context);
	}
	load("cgos_analysis.js", "function parseCgosAnalysis");
	load("wgo.js", "WGo.filterHTML =", "//---------------------- WGo.Board");
	load("basicplayer.commentbox.js", "CommentBox.prototype.getCommentText =", "\n/**");
	load("basicplayer.infobox.js", "const rootValue =", "\n/**");
	load("player.cgos.js", "function parseCoord", "\nconst ensureNodeId");
	load("player.cgos.js", "function winrate", "\nconst kifu_loaded");
	load("player.cgos.js", "function parseAndCacheCC", "\n// basic updating function");
	return { ...context, warnings, updateInfoBox: runInNewContext("update", context) };
}

const payload = '<img src=x onerror=alert(1)>';

test("info box prefers root values, including zero, for either player", () => {
	const { updateInfoBox, WGo } = loadAnalysis();
	for (const color of [WGo.B, WGo.W]) {
		const box = {
			black: { info: { caps: { val: {} }, win: { val: {} }, score: { val: {} } } },
			white: { info: { caps: { val: {} }, win: { val: {} }, score: { val: {} } } }
		};
		const event = {
			node: { move: { c: color }, CC: JSON.stringify({
				winrate: 0, score: 0, moves: [{ winrate: 0.75, score: 2.5 }]
			}) },
			position: { capCount: {} }
		};
		updateInfoBox.call(box, event);
		const player = color === WGo.B ? box.black : box.white;
		const other = color === WGo.B ? box.white : box.black;
		assert.equal(player.info.win.val.innerHTML, "0.00");
		assert.equal(player.info.score.val.innerHTML, "0.00");
		assert.equal(other.info.win.val.innerHTML, undefined);
		assert.equal(other.info.score.val.innerHTML, undefined);
	}
});

test("info box falls back to best move values and tolerates missing analysis values", () => {
	const { updateInfoBox, WGo, warnings } = loadAnalysis();
	for (const root of [{}, { winrate: null, score: null }]) {
		for (const moves of [undefined, [], [{ winrate: 0, score: 0 }], [{ winrate: 0.75, score: -2.5 }]]) {
			const box = { black: { info: { win: { val: {} }, score: { val: {} } } } };
			updateInfoBox.call(box, {
				node: { move: { c: WGo.B }, CC: JSON.stringify({ ...root, moves }) },
				position: { capCount: {} }
			});
			assert.equal(box.black.info.win.val.innerHTML, moves?.length ? (moves[0].winrate * 100).toFixed(2) : undefined);
			assert.equal(box.black.info.score.val.innerHTML, moves?.length ? moves[0].score.toFixed(2) : undefined);
		}
	}
	assert.equal(warnings.length, 0);
});

test("HTML filtering rejects arrays and objects and escapes text", () => {
	const { WGo } = loadAnalysis();
	for (const value of [[payload], { toString: payload }, null, undefined]) {
		assert.equal(WGo.filterHTML(value), "");
	}
	assert.equal(WGo.filterHTML(payload), "&lt;img src=x onerror=alert(1)&gt;");
	assert.equal(WGo.filterHTML("&lt;b&gt;"), "&amp;lt;b&amp;gt;");
	assert.equal(WGo.filterHTML(0), "0");
	assert.equal(WGo.filterHTML(false), "false");
});

test("analysis parser rejects primitives and malformed move structures", () => {
	const { parseCgosAnalysis, warnings } = loadAnalysis();
	for (const value of [
		123, true, "foo", [], null,
		{ moves: {} }, { moves: "D4" }, { moves: [null] },
		{ moves: [[]] }, { moves: [123] },
		{ moves: [{ move: [payload] }] },
		{ moves: [{ move: { toString: payload } }] },
		{ moves: [{ pv: ["D4"] }] }
	]) {
		assert.equal(parseCgosAnalysis(JSON.stringify(value)), null);
	}
	assert.equal(parseCgosAnalysis("broken JSON"), null);
	assert.equal(warnings.length, 1);
	const valid = { winrate: 0.6, moves: [{ move: "D4", pv: "D4 Q16" }] };
	assert.equal(JSON.stringify(parseCgosAnalysis(JSON.stringify(valid))), JSON.stringify(valid));
});

test("comment rendering rejects array moves on both move and PV paths", () => {
	const { CommentBox } = loadAnalysis();
	const render = CommentBox.prototype.getCommentText;
	for (const info of [{ move: [payload] }, { move: [payload], pv: "D4 Q16" }]) {
		assert.equal(render("normal comment", false, false, JSON.stringify({ moves: [info] })), "<p>normal comment</p>");
	}
});

test("string moves, PVs, and ordinary comments are escaped", () => {
	const { CommentBox } = loadAnalysis();
	const render = CommentBox.prototype.getCommentText;
	const html = render(payload, false, false, JSON.stringify({ moves: [{ move: payload, pv: "D4" }] }));
	assert.equal(html.includes("<img"), false);
	assert.ok(html.includes("&lt;img"));
	const valid = render("hello\nworld", false, false, JSON.stringify({
		visits: 100, winrate: 0.6, score: 1.5,
		moves: [{ move: "D4", pv: "Q16 C3", visits: 50, winrate: 0.5, score: 0, prior: 0.2 }]
	}));
	assert.ok(valid.includes("<p>hello</p><p>world</p>"));
	assert.ok(valid.includes("win:60.0%"));
	assert.ok(valid.includes("score:1.5"));
	assert.ok(valid.includes('1:<a href="javascript:void(0)" class="wgo-move-link">D4</a>'));
	assert.ok(valid.includes('2:<a href="javascript:void(0)" class="wgo-move-link">Q16</a>'));
});

test("invalid analysis never leaves partial headings or hides the comment", () => {
	const { CommentBox, warnings } = loadAnalysis();
	const render = CommentBox.prototype.getCommentText;
	for (const value of [123, true, "foo", [], { moves: [null] }, { moves: [{ pv: 123 }] },
		{ visits: { toString: 1 } }, { visits: 10, moves: [{ score: { toString: 1 } }] }]) {
		assert.equal(render("keep", false, false, JSON.stringify(value)), "<p>keep</p>");
	}
	assert.equal(warnings.length, 2);
});

test("failed JSON and malformed analysis are cached after one attempt", () => {
	const { parseAndCacheCC, warnings } = loadAnalysis();
	for (const CC of ["broken JSON", '{"moves":[null]}']) {
		const node = { CC };
		assert.equal(parseAndCacheCC(node, { size: 19 }), null);
		assert.equal(parseAndCacheCC(node, { size: 19 }), null);
		assert.equal(node._cgosCC, null);
	}
	assert.equal(warnings.length, 1);
});

test("interpretation exceptions are cached and valid PVs still parse", () => {
	const { parseAndCacheCC } = loadAnalysis();
	const invalid = { CC: '{"winrate":{"toString":1}}' };
	assert.throws(() => parseAndCacheCC(invalid, { size: 19 }));
	assert.equal(parseAndCacheCC(invalid, { size: 19 }), null);
	const node = { CC: '{"winrate":0.6,"score":1.5,"moves":[{"move":"D4","pv":"Q16 C3"}]}' };
	const result = parseAndCacheCC(node, { size: 19 });
	assert.equal(result.winrate, 60);
	assert.equal(result.moveInfoList.length, 1);
	assert.equal(JSON.stringify(result.moveInfoList[0].pv), "[[3,15],[15,3],[2,16]]");
	assert.equal(parseAndCacheCC(node, { size: 19 }), result);
});
