# ShopPilot AI — Customer Knowledge Base

**Document Scope:** Public customer-facing policies and supported application features  
**Currency:** Indian Rupees (INR, ₹) for all catalogue products and new orders

---

## 1. Products, Pricing, and Shopping Cart

- All products in the ShopPilot catalogue are priced in **INR (₹)**.
- You can browse products, check live prices and stock availability, and add items to your shopping cart on the **Products** page and **Shopping Cart**.
- ShopPilot AI chat can answer product questions and prepare a proposed order for you, which you must explicitly confirm before a **Pending** order is created.
- Promo codes, coupons, and partial-item checkout modifications after order creation are not supported.

---

## 2. Orders and Order Statuses

Every order in ShopPilot has one of seven statuses:

1. **Pending** — Order created and awaiting simulated payment. Unpaid Pending orders expire automatically **30 minutes** after creation, which cancels the order and restores item stock.
2. **Confirmed** — Simulated payment succeeded; the order is awaiting fulfilment.
3. **Processing** — Fulfilment has begun.
4. **Shipped** — The order has been dispatched.
5. **Delivered** — The order has been delivered.
6. **Cancelled** — The order was cancelled (or expired unpaid).
7. **Refunded** — A full refund for the order has been settled.

---

## 3. Simulated Payments (Important Notice)

- **ShopPilot uses simulated payments only.** No real financial transactions, credit/debit cards, UPI, netbanking, wallets, or cash-on-delivery charges are processed.
- Payments are customer-initiated actions in the ShopPilot app on the **Shopping Cart** (at checkout) or on your **Order Details** page, where you can simulate a successful or failed payment.
- ShopPilot AI chat **cannot** execute or collect payments on your behalf. The AI assistant can check your verified payment status and direct you to your **Order Details** page to complete simulated payment.

---

## 4. Order Cancellation Policy

- **Eligible Statuses:** Self-service **whole-order** cancellation is available **only** while an order's status is **Pending** or **Confirmed**.
- **Ineligible Statuses:** Once an order enters **Processing**, **Shipped**, **Delivered**, **Cancelled**, or **Refunded**, it can no longer be cancelled.
- **Scope:** Only **whole-order** cancellations are supported; partial-item cancellations are not available.
- **How to Cancel:**
  - **In AI Chat:** Ask ShopPilot AI to cancel an eligible order and confirm the cancellation confirmation card.
  - **On Your Order Details Page:** Open the order from **Orders** and use the cancellation option if the order is **Pending** or **Confirmed**.
- **What Happens When You Cancel:**
  - **Unpaid (Pending) order:** The order is cancelled immediately, item stock is restored, and no refund is needed (`₹0.00`).
  - **Paid (Confirmed) order:** The order is cancelled immediately and item stock is restored so it cannot be shipped. A simulated refund is then processed according to the Refund Policy below.

---

## 5. Return and Refund Policy

- **Return Eligibility:**
  - Only **whole-order** returns for **Delivered** orders are supported. Partial-item returns are not available.
  - Unless a specific order policy states otherwise, the standard return window is **30 days** from the verified delivery date.
  - Orders that already have an active return request or refund decision, or that contain final-sale items, are not eligible for a new return.
- **How to Request a Return:**
  - **In AI Chat:** Ask ShopPilot AI to start a return for a delivered order, provide your reason for the return, and confirm the return confirmation card.
  - **On Your Order Details Page:** Open the delivered order from **Orders** and submit a return request with your reason.
- **Return Inspection:**
  - Returned items are recorded as pending inspection and must be inspected by a ShopPilot administrator before inventory is restocked or discarded.
- **Simulated Refunds (Important Notice):**
  - **ShopPilot refunds are simulated in-app refunds**, not real banking, card, or UPI transfers.
  - Eligible refunds of **₹500.00 or less** (inclusive) are approved and settled automatically as simulated refunds.
  - Eligible refunds **above ₹500.00** require **administrator approval** before simulated settlement.
  - No return shipping deductions are applied.
- **Replacements:**
  - Direct product replacements or exchanges are not supported. To obtain a different item, place a new order through the **Products** page and **Shopping Cart**.

---

## 6. Shipping, Delivery, and Tracking

- ShopPilot records order lifecycle stages (**Pending**, **Confirmed**, **Processing**, **Shipped**, **Delivered**) on your **Order Details** page and in AI chat.
- **Not Available:** Live courier tracking, external carrier tracking numbers, real-time delivery timestamps or arrival ETAs, shipping-tier selection (such as express delivery), and separate shipping charges are not available in ShopPilot.

---

## 7. Invoices and Support Channels

- **Invoices:** Downloadable PDF invoices are not available. You can view your order items, purchase prices, totals, and payment status on your **Order Details** page.
- **Support Tickets:**
  - You can create and track support tickets in the app under **My Tickets** and the support ticket form, or ask ShopPilot AI in chat to prepare a support ticket for your confirmation.
  - Photo or file uploads and external support channels (phone, email, or WhatsApp) are not supported.
