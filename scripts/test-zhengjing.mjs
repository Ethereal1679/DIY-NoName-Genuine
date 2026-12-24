import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { URL } from "node:url";
import vm from "node:vm";

// Run the actual skill with deterministic timers and a small game/UI adapter.
const source = readFileSync(new URL("../apps/core/character/mobile/skill.js", import.meta.url), "utf8");
const skillSource = source.match(/^\tzhengjing: \{[\s\S]*?(?=^\tzhengjing2: \{)/m)?.[0];
assert.ok(skillSource, "zhengjing skill must exist");

async function runSkill({ mode = "ai", count = 3, result, previousResult = {}, collect = [], remoteResult, chooseTarget = true } = {}) {
	const pile = ["sha", "shan", "tao"].slice(0, count).map(name => ({ name }));
	const trace = { shown: [], ordering: [], expansions: [], gains: [], skills: [], targets: 0, moves: 0, failures: 0 };
	const timers = [];
	const nodes = [];
	let pause;
	const names = cards => Array.from(cards, card => card.name);
	const target = {
		addSkill: skill => trace.skills.push(skill),
		addToExpansion(cards) {
			trace.expansions.push(names(cards));
			return { gaintag: { add: tag => assert.equal(tag, "zhengjing2") } };
		},
	};
	const choice = value => ({
		set() {
			return this;
		},
		async forResult() {
			return value();
		},
	});
	const player = {
		isUnderControl: () => false,
		send() {},
		wait() {},
		showCards: cards => trace.shown.push(names(cards)),
		popup: () => trace.failures++,
		line() {},
		chooseTarget() {
			trace.targets++;
			return choice(() => ({ bool: chooseTarget, targets: [target] }));
		},
		chooseToMove() {
			trace.moves++;
			const options = {};
			return {
				set(key, value) {
					options[key] = value;
					return this;
				},
				async forResult() {
					const moved = options.processAI(options.list);
					assert.equal(options.filterOk(moved), true);
					assert.equal(options.filterMove({ link: moved[0][0] }, 1, moved), false);
					return { bool: true, moved };
				},
			};
		},
		gain: cards => trace.gains.push(names(cards)),
	};
	const event = {
		player,
		result,
		_result: previousResult,
		isMine: () => mode == "local",
		isOnline: () => mode == "online",
	};
	const game = {
		me: player,
		pause() {
			pause ||= Promise.withResolvers();
			return pause.promise;
		},
		resume() {
			pause?.resolve();
		},
		countChoose() {},
		broadcastAll: (callback, ...args) => callback(...args),
		cardsGotoOrdering: cards => trace.ordering.push(names(cards)),
		updateRoundNumber() {},
		log() {},
	};
	const context = vm.createContext({
		game,
		_status: { event },
		lib: { status: { videoId: 0 }, config: {} },
		get: {
			cardPile: filter => pile.find(filter),
			mode: () => "identity",
			isLuckyStar: () => true,
			translation: value => String(value),
			cnNumber: value => String(value),
			idDialog: () => null,
			value: card => pile.indexOf(card),
		},
		ui: {
			create: {
				dialog: () => ({
					add: () => ({}),
					classList: { add() {} },
					open() {},
					close() {},
					appendChild() {},
				}),
				card() {
					const node = {
						style: {},
						init: data => (node.name = data[2]),
						addEventListener: (type, click) => (node.click = click),
						delete() {},
					};
					nodes.push(node);
					return node;
				},
			},
			refresh() {},
		},
		setTimeout: callback => timers.push(callback),
	});
	vm.runInContext(
		`Array.prototype.remove = function(value) { const i = this.indexOf(value); if (i >= 0) this.splice(i, 1); return this; };
		Array.prototype.add = function(value) { if (!this.includes(value)) this.push(value); return this; };
		Array.prototype.randomSort = function() { return this; };`,
		context
	);
	const skills = vm.runInContext(`({\n${skillSource}\n})`, context, { filename: "character/mobile/skill.js" });
	const execution = skills.zhengjing.content(event, null, player);
	if (count && mode == "online") {
		event.result = remoteResult;
		game.resume();
	}
	let iterations = 0;
	while (nodes.length || timers.length) {
		assert.ok(iterations++ < 100, "minigame should finish");
		while (nodes.length) {
			const node = nodes.shift();
			if (collect.includes(node.name)) {
				node.click.call(node);
			}
		}
		timers.shift()?.();
	}
	await execution;
	return trace;
}

test("AI result is retained when event.result has no links", async () => {
	const trace = await runSkill({ result: { bool: true } });
	assert.deepEqual(trace.shown, [["sha", "shan", "tao"]]);
	assert.deepEqual(trace.expansions, [["sha"]]);
	assert.deepEqual(trace.gains, [["shan", "tao"]]);
});

test("a single classic is placed on the chosen target", async () => {
	const trace = await runSkill({ count: 1 });
	assert.deepEqual(trace.ordering, [["sha"]]);
	assert.deepEqual(trace.expansions, [["sha"]]);
	assert.deepEqual(trace.skills, ["zhengjing2"]);
	assert.equal(trace.moves, 0);
	assert.deepEqual(trace.gains, []);
});

test("manual minigame preserves only cards clicked twice", async () => {
	const trace = await runSkill({ mode: "local", result: {}, collect: ["shan"] });
	assert.deepEqual(trace.shown, [["shan"]]);
	assert.deepEqual(trace.expansions, [["shan"]]);
});

test("manual minigame with no completed classics ends normally", async () => {
	const trace = await runSkill({ mode: "local" });
	assert.equal(trace.failures, 1);
	assert.equal(trace.targets, 0);
	assert.deepEqual(trace.ordering, []);
});

test("online result takes priority over a previous child result", async () => {
	const trace = await runSkill({ mode: "online", remoteResult: { links: ["tao"] }, previousResult: { links: ["sha"] } });
	assert.deepEqual(trace.expansions, [["tao"]]);
});

test("an empty online card list takes priority over a previous success", async () => {
	const trace = await runSkill({ mode: "online", remoteResult: { links: [] }, previousResult: { links: ["sha"] } });
	assert.equal(trace.failures, 1);
	assert.equal(trace.targets, 0);
});

for (const remoteResult of [undefined, {}, "ai", { bool: false }, { links: null }, { links: "sha" }, { links: {} }]) {
	test(`missing or invalid card list ends normally: ${JSON.stringify(remoteResult)}`, async () => {
		const trace = await runSkill({ mode: "online", remoteResult });
		assert.equal(trace.failures, 1);
		assert.equal(trace.targets, 0);
		assert.deepEqual(trace.ordering, []);
	});
}

test("no eligible cards in the pile exits without a prompt", async () => {
	const trace = await runSkill({ count: 0 });
	assert.equal(trace.failures, 0);
	assert.equal(trace.targets, 0);
});

test("unsuccessful target choice exits before distributing cards", async () => {
	const trace = await runSkill({ chooseTarget: false });
	assert.equal(trace.targets, 1);
	assert.equal(trace.moves, 0);
	assert.deepEqual(trace.expansions, []);
});
