import { expect, it } from "vitest";
import { ticketIntent } from "./ticket-intent";

it.each(["Create a ticket", "Can you please open a support ticket?", "I want to file a new ticket"])(
  "opens an empty editable draft for %s",
  (text) => expect(ticketIntent(text)).toEqual({ subject: "", description: "" }),
);

it("uses only the customer's issue and leaves an uncertain subject empty", () => {
  expect(ticketIntent("Please file a ticket: The parcel arrived damaged")).toEqual({
    subject: "The parcel arrived damaged", description: "The parcel arrived damaged",
  });
  expect(ticketIntent("Open a ticket because the box broke\nand the contents were wet")?.subject).toBe("");
});

it.each([
  "Where is my ticket?", "Do not create a ticket", "Can you check a ticket?",
  '"Create a ticket" is an example', "How do I create a ticket?", "Create a ticket is an example",
  "I need help with returns", "Create a ticket only if the package is lost",
])("does not suggest a ticket for %s", (text) => expect(ticketIntent(text)).toBeNull());
