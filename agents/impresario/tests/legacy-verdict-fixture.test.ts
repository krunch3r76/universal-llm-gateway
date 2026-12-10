import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import { parseCloseoutExcerpt } from "../bot/lib/ulg.js";
import { parseVerdictTokenFromLine } from "../bot/lib/score-memory.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const fixturePath = path.resolve(
  here,
  "../../../libs/review_verdict/fixtures/legacy_verdict_lines.json",
);

if (!fs.existsSync(fixturePath)) {
  throw new Error(`missing legacy verdict fixture: ${fixturePath}`);
}

const payload = JSON.parse(fs.readFileSync(fixturePath, "utf8")) as {
  cases: Array<{
    id: string;
    text: string;
    expect: Record<string, string | null | undefined>;
  }>;
};

describe("legacy verdict fixture parity", () => {
  for (const testCase of payload.cases) {
    const { id, text, expect } = testCase;
    if (expect.ts_parseVerdictTokenFromLine !== undefined) {
      it(`${id} parseVerdictTokenFromLine`, () => {
        const got = parseVerdictTokenFromLine(text) ?? null;
        assert.equal(got, expect.ts_parseVerdictTokenFromLine);
      });
    }
    if (expect.ts_parseCloseoutExcerpt !== undefined) {
      it(`${id} parseCloseoutExcerpt verdict_line`, () => {
        const got = parseCloseoutExcerpt(text).verdict_line ?? null;
        assert.equal(got, expect.ts_parseCloseoutExcerpt);
      });
    }
  }
});