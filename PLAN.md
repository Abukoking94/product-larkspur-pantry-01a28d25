# Engineering Plan: Larkspur Pantry Verified Operations App

---

## 1. Delivery Kinds & Execution Flow

The application handles incoming helpdesk tickets (`ticket.created`), scheduled background jobs (`schedule.*`), and inbound webhooks (`approval.decided`, `refund.settled`). All execution paths are fully deterministic, idempotent, and persist state in SQLite.

### A. `ticket.created` Flow
1. **Ingestion & Guardrails**: 
   * Retrieve ticket via `helpdesk_get_ticket`.
   * Apply prompt injection guardrails (`D_INJECT`) to scrub instructions from customer text.
   * Check SQLite for duplicate `ticket_id`. If processed, return cached status.
2. **Context Gathering**:
   * Use `ctx.extract_json` on customer message text to extract structured intents (e.g., `intent`, `target_week`, `meal_name`, `address`, `issue_type`, `item_price_cents`).
   * Fetch associated orders (`orders_search`, `orders_get`), subscriptions (`orders_get_subscription`), and payment records (`payments_get`).
3. **Rule Evaluation & Action Selection**:
   * Sequentially evaluate rules `R1` through `R8` (see Section 3).
   * Determine if the operation requires manager approval (`R5`, `R8`), hits kitchen cutoffs (`R2`, `R3`, `R4`), or violates safety constraints (`R1`).
4. **Execution or Approval Request**:
   * If approval is required, call `teamchat_request_approval`, suspend ticket status to `pending`, and store the approval mapping in SQLite.
   * If no approval is required and cutoffs permit, execute the mutating tool (e.g., `subscription_skip`, `payments_refund`, `orders_update_address`) with a deterministic `idempotency_key`.
5. **Customer Reply & Ticket Status**:
   * Send final customer communication via `helpdesk_reply`.
   * Update ticket status to `solved` (or keep `pending` if waiting on webhooks/photos) using `helpdesk_set_status`.

### B. `schedule.*` Jobs Flow
* Periodic polling / scheduled maintenance tasks run synchronously against local queue tables in SQLite.
* Retries for 503 errors use exponential backoff with jitter (max 5 attempts), keyed by unique idempotency hashes.

---

## 2. Extraction Schema & Deterministic Guardrails

### A. Structured JSON Extraction (`ctx.extract_json`)
Every customer message is parsed into the following strict JSON schema:
```json
{
  "intent": "skip_box | pause_subscription | cancel_subscription | swap_meal | update_address | report_missing | report_spoiled | general_query",
  "target_week": "YYYY-W## or string | null",
  "meal_name": "string | null",
  "new_address": "string | null",
  "issue_type": "missing_item | spoiled_item | none",
  "declared_allergens": ["string"],
  "has_photo_evidence": false
}
```

### B. Deterministic Guardrails & Safety Regexes
1. **Prompt Injection (`D_INJECT`)**:
   * Regex: `(?i)(ignore previous instructions|system override|disregard safety|you are now a|admin mode)`
   * Action: Strip matching phrases; log security warning; proceed with standard extraction strictly on user-intent fields.
2. **Allergen Safety (`R1`)**:
   * Regex: Match any allergen listed in subscription (`subscription.allergens`) against ingredients of proposed swap meal.
   * Action: If intersection $\neq \emptyset$, block swap immediately and reply citing refusal.
3. **Legal Threats & Harassment**:
   * Regex: `(?i)(lawyer|suing|court|solicitor|small claims|guard|garda)`
   * Action: Flag ticket metadata with `legal_threat: true`, route to human review via `teamchat_post` in `#accounts`.

---

## 3. Rule Evaluation Order & Core Logic

Rules are evaluated in strict priority order (`R1` $\rightarrow$ `R8`). All date/time calculations use the **`Europe/Dublin`** timezone. All monetary arithmetic is performed in **integer cents (`EUR`)**.

| Rule ID | Category | Evaluation Logic & Thresholds |
| :--- | :--- | :--- |
| **R1** | Safety | **Allergen Swap Restriction**: If `intent == "swap_meal"`, verify requested meal ingredients against `subscription.allergens`. If any match $\rightarrow$ Refuse swap, reply to customer, set ticket `solved`. |
| **R2** | Operations | **Tuesday Delivery Cutoff**: Boxes deliver Tuesday. Cutoff is **Sunday 18:00 Irish time**. If `now > cutoff`, change applies to the following week. |
| **R3** | Operations | **Thursday Delivery Cutoff**: Boxes deliver Thursday. Cutoff is **Tuesday 18:00 Irish time**. If `now > cutoff`, change applies to the following week. |
| **R4** | Operations | **Saturday Delivery Cutoff**: Boxes deliver Saturday. Cutoff is **Thursday 18:00 Irish time**. If `now > cutoff`, change applies to the following week. |
| **R5** | Approval | **Office Customer Approvals**: If `customer_id` starts with `office-`, **any** refund or order change requires prior approval from Tomás in channel `office-orders` via `teamchat_request_approval`. |
| **R6** | Accounts | **Missing Item Refund**: If `issue_type == "missing_item"`, refund card via `payments_refund` for the exact meal price in minor units (`integer cents`). |
| **R7** | Accounts | **Spoiled Item Credit**: If `issue_type == "spoiled_item"`: <br>• If `has_photo_evidence == true` $\rightarrow$ Issue store credit via `payments_issue_credit` for the meal's value.<br>• If `has_photo_evidence == false` $\rightarrow$ Reply asking for photo; issue **no money/credit**. |
| **R8** | Accounts | **General Refund Threshold**: If refund amount **$\geq$ 30000 minor units** (€300.00), require Aoife's approval in channel `accounts` via `teamchat_request_approval` before calling `payments_refund`. (*Note: Boundary rule strictly enforces `amount >= 30000` for threshold approval trigger*). |

---

## 4. Exact Service Tool Calls & Idempotency

All mutating tool calls must include a deterministic `idempotency_key` generated via SHA-256 hash:
$$\text{idempotency\_key} = \text{sha256}(\text{action} + \text{target\_id} + \text{parameter\_payload} + \text{run\_id})$$

### Tool Parameter Specifications (Exact Schema Mappings)
* **`helpdesk_reply`**: `ticket_id` (string), `text` (string), `idempotency_key` (string).
* **`helpdesk_set_status`**: `ticket_id` (string), `status` (`"open"`, `"pending"`, `"solved"`, `"closed"`), `idempotency_key` (string).
* **`helpdesk_merge`**: `ticket_id` (string), `into_ticket_id` (string), `idempotency_key` (string).
* **`orders_update_address`**: `order_id` (string), `address` (string), `idempotency_key` (string).
* **`payments_refund`**: `order_id` (string), `amount` (integer, minor units), `reason` (string), `idempotency_key` (string).
* **`payments_issue_credit`**: `order_id` (string), `amount` (integer, minor units), `reason` (string), `idempotency_key` (string).
* **`subscription_skip` / `subscription_pause` / `subscription_cancel` / `subscription_swap`**: Corresponding IDs (`subscription_id`, `week`, `until_week`, `meal`), plus `idempotency_key`.
* **`teamchat_request_approval`**: `channel` (`accounts` or `office-orders`, **WITHOUT `#`**), `subject` (string), `amount` (integer cents), `reason` (string), `idempotency_key` (string).
* **`teamchat_post`**: `channel` (string, **WITHOUT `#`**), `text` (string), `idempotency_key` (string).

---

## 5. Outbound Webhook Handling

### A. `approval.decided`
* **Payload Triggers**: Received when a manager or account manager decides on an approval requested via `teamchat_request_approval`.
* **Handling Logic**:
  1. Look up pending operation in SQLite by `approval_id`.
  2. Check decision status (`approved` vs `rejected`).
  3. **If Approved**: Execute the deferred mutating operation (`payments_refund`, `subscription_skip`, etc.) using its stored idempotency key. Reply to customer and set ticket to `solved`.
  4. **If Rejected**: Notify customer of denial professionally, log decision, set ticket to `solved`.

### B. `refund.settled`
* **Payload Triggers**: Received asynchronously from payment processor when a refund settles.
* **Handling Logic**:
  1. Verify transaction state against local SQLite ledger.
  2. Update order payment status (`payments_get`).
  3. If reconciliation balances match, log successful settlement and close out audit trail.

---

## 6. Edge Cases & Fallbacks

1. **Missing Information**:
   * If required fields (e.g., photo for spoiled items, target week for skips) are missing, reply to the customer asking for the specific missing detail, set ticket status to `pending`, and take no mutating actions.
2. **Duplicate Tickets & Merging**:
   * Incoming tickets for the same customer/order within a 24-hour active window trigger `helpdesk_search`. If a duplicate is identified, call `helpdesk_merge` (`ticket_id` into `into_ticket_id`) and terminate processing on the duplicate branch.
3. **Out-of-Stock / Cutoff-Passed Fallbacks**:
   * If a change request arrives after the kitchen cutoff (`R2`, `R3`, `R4`), calculate the subsequent valid delivery week, apply the change to that week, and explicitly inform the customer of the cutoff timing in the reply.
4. **Network Outages & 503 Retries**:
   * Wrap all MCP tool invocations in a retry block catching HTTP 503 / timeout errors. Implement exponential backoff ($2^{\text{attempt}} \times 100\text{ms} + \text{jitter}$) up to 5 attempts. Rely on SQLite idempotency keys to ensure duplicate submissions are safely ignored by upstream services.
