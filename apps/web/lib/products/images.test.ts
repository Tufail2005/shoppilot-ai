import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, it } from "vitest";
import { getProductImage, SEED_SKUS } from "./images";

it("keeps product SKUs aligned with the seed and mapped images present", () => {
  const seed = readFileSync(resolve("../../supabase/seed.sql"), "utf8");
  const skus = [...seed.matchAll(/'10000000-0000-0000-0000-\d+'(?:::uuid)?, '([A-Z]+-\d+)'/g)]
    .map((match) => match[1]);
  expect([...SEED_SKUS].sort()).toEqual(skus.sort());
  for (const sku of SEED_SKUS) {
    const image = getProductImage(sku);
    if (image) expect(existsSync(resolve(`public${image}`)), sku).toBe(true);
  }
  expect(getProductImage("UNRECOGNIZED-001")).toBeNull();
});
