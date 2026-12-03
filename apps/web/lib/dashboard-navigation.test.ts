import { expect, it } from "vitest";
import { dashboardCurrent } from "./dashboard-navigation";

it("marks the exact dashboard page or the parent workspace of a detail page", () => {
  expect(dashboardCurrent("/dashboard", "/dashboard")).toBe("page");
  expect(dashboardCurrent("/dashboard/tickets", "/dashboard")).toBeUndefined();
  expect(dashboardCurrent("/dashboard/tickets", "/dashboard/tickets")).toBe("page");
  expect(dashboardCurrent("/dashboard/tickets/id", "/dashboard/tickets")).toBe("location");
  expect(dashboardCurrent("/dashboard/escalations/id", "/dashboard/escalations")).toBe("location");
  expect(dashboardCurrent("/dashboard/knowledge-base", "/dashboard/knowledge-base")).toBe("page");
  expect(dashboardCurrent("/dashboard/ai-operations", "/dashboard/ai-operations")).toBe("page");
  expect(dashboardCurrent("/dashboard/knowledge-base", "/dashboard/ai-operations")).toBeUndefined();
  expect(dashboardCurrent("/dashboard/tickets-extra", "/dashboard/tickets")).toBeUndefined();
});
