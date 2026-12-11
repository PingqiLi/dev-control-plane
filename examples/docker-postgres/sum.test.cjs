const assert = require("node:assert/strict");
const test = require("node:test");

test("sum of the first three positive integers", () => {
  assert.equal([1, 2, 3].reduce((total, value) => total + value, 0), 6);
});
