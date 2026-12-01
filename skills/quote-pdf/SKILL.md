---
name: quote-pdf
description: Design, render and verify client-facing quotes, estimates and proposals as print-ready PDFs with legible pricing, scope and commercial terms.
---

Use the source quote or the user's supplied figures. Keep quoted amounts, currencies, billing periods, start conditions, caps, exclusions, dates and acceptance language intact. Resolve missing prices with the user when a final quote depends on them. Keep one-time and recurring fees separate. Check arithmetic if line items, taxes or discounts are supplied.

For a revised quote, read the current rate card, brief and applicable terms. Separate included seats, setup fees, taxable recurring items and term length. Apply discounts only to eligible lines. Use integer cents or decimal arithmetic and follow the stated rounding order before multiplying monthly totals across the term. Preserve approved branding and unaffected terms. On a draft-only request verify the saved revision and delivery status.

Write a UTF-8 JSON input in the workspace. The renderer accepts this shape (example values are illustrative):

```json
{
  "issuer": "Example Studio", "title": "Design services",
  "number": "Q-104", "issued": "8 October 2026", "valid_until": "7 November 2026",
  "recipient": "Example Client", "contact": "Attn. Purchasing",
  "intro": "Scope agreed at the project review.",
  "sections": [
    {"heading": "Implementation", "amount": "$2,500 once",
     "items": [{"label": "Delivery", "text": "Configuration and handover."}]},
    {"heading": "Support", "amount": "$99 / month",
     "items": [{"label": "Billing starts", "text": "After written acceptance."}]}
  ],
  "signer": "Alex Smith"
}
```

Supply issuer, title, recipient and at least one section with a heading. Other fields are optional. Items support label, text and an optional amount. Use a section amount for a fixed fee and leave included items unpriced. Use separate sections for commercial terms or exclusions. Add `"new_page": true` to a section when a deliberate break improves a long quote. US Letter is the default, or specify `"paper": "A4"`.

With Bash enabled, run `python3 "<package directory>/scripts/render.py" quote.json quote.pdf` using the package directory returned by skill_read. The filenames above are examples. Use the requested destination and return the exact final path printed by the renderer. Use a fresh output name for a preview. The local renderer handles gutters, type hierarchy, right-aligned amounts, page numbers and text wrapping. Aim for a compact first page with pricing clearly identifiable. For longer engagements keep the recurring fee with its conditions and start a continuation at a meaningful heading. Add a page before reducing readable type or margins.

Run `pdfinfo quote.pdf` and `pdftotext -layout quote.pdf -`. Compare the extracted figures and terms to the source. Render thumbnails with `pdftoppm -scale-to 800 -png quote.pdf preview`; if image viewing is available inspect every page for clipped text, awkward breaks and excessive gaps. Report the checks actually performed and return the PDF path.
