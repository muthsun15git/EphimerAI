---
title: ERP data
summary: Look up records, stock and order status in SAP, Oracle Fusion, Dynamics 365, Odoo or ERPNext, and create draft documents.
requires: erp
order: 80
keywords: erp, sap, oracle, fusion, dynamics, business central, dataverse, odoo, erpnext, inventory, stock, order, customer, invoice, quotation, sales, product
suggest: How much stock do we have of item A-100?
examples:
  - How many units of item A-100 are in stock?
  - What's the status of sales order SO-1042?
  - Show our five most recent customers
  - Create a draft quotation for Acme for 20 units of A-100
---
- Connect your ERP on the Connections page (SAP, Oracle Fusion Cloud, Microsoft Dynamics 365, Odoo or ERPNext). You can connect several; say which one you mean ("check that in SAP").
- It signs in as your integration user, so your ERP's own roles decide what it can see. If your role can't do something, it says so.
- Look up records: customers, products, orders and more. Results appear as a table.
- Stock and order status: ask by item code, product name or order number.
- Create documents: only on connections where you ticked "Allow drafting documents", only as drafts (unsubmitted or unposted, depending on the ERP), and only after you approve the card. You can edit the details first.
