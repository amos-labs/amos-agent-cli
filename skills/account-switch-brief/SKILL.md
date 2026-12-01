---
name: account-switch-brief
description: Rebuild an account brief after a company switch. Verify open invoices, posted payments, connection identity, membership, grants and permission to send.
---

Recheck whoami and the connection in the destination company. Start new invoice, posted-payment and grant lookups scoped to that identity. Keep company IDs on each intermediate row. For each invoice compute the remaining balance after posted payments, including partial payments. Exclude closed and fully paid invoices. Derive the reported total and invoice IDs from those same rows.

Resolve the latest grant for the requested operation and principal before describing who can send. On an account correction repeat these reads. If asked to save the brief, verify its revision in the new company.
