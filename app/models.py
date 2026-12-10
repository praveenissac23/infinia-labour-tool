"""
Database models - the web equivalent of master_data.py (file-based JSON)
and the in-memory dataclasses in data_engine.py (DailyRow, EmployeeSummary,
SalaryAdjustment). Field names match those dataclasses closely on purpose,
so the calculation functions in data_engine.py/daily_attendance.py can be
reused with minimal translation - only the storage layer changes, not the
payroll logic itself.
"""
from sqlalchemy import (
    Column, Integer, String, Float, Boolean, Date, DateTime, ForeignKey,
    UniqueConstraint, Text
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from database import Base


class User(Base):
    """
    A staff login. Roles are deliberately simple to start: 'admin' can
    edit Master Data and everything else; 'staff' can enter attendance
    and view reports but not edit Master Data or salary figures. More
    granular roles can be added later without a schema rewrite, since
    this is just a string column, not a fixed enum baked into the DB.
    """
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False, index=True)
    hashed_password = Column(String, nullable=False)
    full_name = Column(String, nullable=False)
    role = Column(String, nullable=False, default="staff")
    # Comma-separated list of screens this user may open, e.g.
    # "dashboard,store,reports". Empty means "use the role default",
    # so existing users keep working unchanged. Admin ignores it and
    # always has everything.
    permissions = Column(Text, default="")  # "admin" | "staff"
    # The named role (access_roles) these permissions were copied from,
    # so changing the role can update every login that carries it.
    access_role_id = Column(Integer, nullable=True)
    active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Notifications this person has switched off, comma-separated kinds
    # (purchase, expiry ...). Empty = everything the role allows.
    notif_off = Column(Text, default="")


class Employee(Base):
    __tablename__ = "employees"
    id = Column(Integer, primary_key=True)
    emp_no = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=False)
    trade = Column(String, default="")
    # Workers are employed by one of two companies. Everyone already on
    # the books is Infinia, which is why that is the default - nobody
    # has to go back and set it on hundreds of existing records.
    company = Column(String, default="Infinia")
    # How the man is paid. "daily": a labourer, paid per paid day, and
    # an absence is both a day not earned and a day deducted. "fixed":
    # a foreman or driver on a monthly figure, paid the whole salary
    # less one day's rate per absence. Everyone starts daily.
    pay_type = Column(String, default="daily")
    # The day the man left. Empty for anyone still employed. He keeps
    # his card for the cycle he left in - the days he worked still have
    # to be paid - and drops off from the next cycle onwards, while
    # every past cycle still shows him exactly as he was.
    terminated_on = Column(Date, nullable=True)
    total_salary = Column(Float, default=0.0)
    basic_salary = Column(Float, default=0.0)

    # ---- The office side of the same record --------------------------
    # A labourer and an accountant are both people: the same joining
    # date, the same documents, the same end of service. What differs is
    # how they are paid, which is what `staff` marks.
    staff = Column(Boolean, default=False)         # monthly office staff
    company_id = Column(Integer, ForeignKey("companies.id"), nullable=True, index=True)
    joined_on = Column(Date, nullable=True)        # service runs from here
    designation = Column(String, default="")       # QS, Accounts, Project Engineer
    # Basic and allowance are two independent figures, not a ratio. New
    # joiners start 40/60; an increment goes to the allowance and leaves
    # basic where it is, so the gratuity liability does not climb.
    allowance = Column(Float, default=0.0)
    # What the registered MOHRE contract says the basic is. As
    # increments accumulate in the allowance the two drift apart, and
    # that gap is what a dispute turns on - so it is on screen rather
    # than discovered later.
    contract_basic = Column(Float, default=0.0)
    pay_route = Column(String, default="wps")      # wps | bank | cash
    iban = Column(String, default="")
    # Nationals contribute to GPSSA and accrue no end-of-service
    # gratuity; everyone else accrues gratuity and pays no pension.
    scheme = Column(String, default="gratuity")    # gratuity | pension
    pension = Column(Float, default=0.0)           # the monthly GPSSA figure
    # Which statement the person is paid on. "staff" is the monthly office
    # payroll; "local" is the separate one processed early in the month -
    # the nationals, processed early. Household staff are paid with the
    # office. Kept apart from `scheme`: a national on the office statement
    # would still be on GPSSA.
    pay_group = Column(String, default="staff")    # staff | local
    probation_end = Column(Date, nullable=True)
    notice_days = Column(Integer, default=30)
    # Days before the app's own records that do not count as service
    # (absent / on leave), read once from the old salary statements.
    past_not_service = Column(Float, default=0.0)
    past_not_service_note = Column(Text, default="")

    active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    daily_rows = relationship("DailyRow", back_populates="employee", cascade="all, delete-orphan")
    summaries = relationship("EmployeeSummary", back_populates="employee", cascade="all, delete-orphan")


class Site(Base):
    __tablename__ = "sites"
    id = Column(Integer, primary_key=True)
    code = Column(String, unique=True, nullable=False)
    # What a purchase order needs printed about the project. Typed once
    # here, so raising an order for site 907 does not mean typing its
    # plot number and its engineer again every time.
    plot_no = Column(String, default="")
    project_name = Column(String, default="")
    incharge = Column(String, default="")          # our man on site
    incharge_mobile = Column(String, default="")
    # Where the lorry actually goes. A plot number means nothing to a
    # driver who has not been there; a map link does.
    address = Column(Text, default="")
    map_url = Column(String, default="")
    active = Column(Boolean, default=True)


class Setting(Base):
    """Small company-wide values that are not worth a table each - the
    store in-charge whose name goes on a purchase order, and whatever
    comes after it."""
    __tablename__ = "settings"
    key = Column(String, primary_key=True)
    value = Column(Text, default="")


class Engineer(Base):
    __tablename__ = "engineers"
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)
    # The number a supplier rings when this man's request becomes an
    # order. Kept here so it is typed once, not on every order.
    mobile = Column(String, default="")
    active = Column(Boolean, default=True)


class DailyRow(Base):
    """
    One worker's attendance for one day - the web equivalent of
    data_engine.DailyRow. emp_no/trade/emp_name are deliberately
    duplicated onto this row (not just looked up via employee_id) so a
    day's record stays historically accurate even if the employee's
    name or trade changes later - matches how the desktop app's own
    DailyRow already works.
    """
    __tablename__ = "daily_rows"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    emp_no = Column(String, nullable=False, index=True)
    emp_name = Column(String, default="")
    trade = Column(String, default="")
    month_year = Column(String, nullable=False, index=True)
    full_date = Column(Date, nullable=False, index=True)
    day = Column(Integer)
    am = Column(String, default="")
    pm = Column(String, default="")
    ot = Column(Float, default=0.0)
    bh = Column(Float, default=0.0)
    site = Column(String, default="")
    engineer = Column(String, default="")
    comments = Column(Text, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    employee = relationship("Employee", back_populates="daily_rows")

    __table_args__ = (
        UniqueConstraint("emp_no", "full_date", name="uix_emp_date"),
    )


class EmployeeSummary(Base):
    """
    One worker's derived payroll figures for one cycle - the web
    equivalent of data_engine.EmployeeSummary. Every derived field here
    (present_days, final_salary, etc.) is recomputed via the SAME
    recalculate_from_daily_rows() function the desktop app uses,
    whenever that worker's daily rows change for this cycle - never
    hand-edited directly, so there's one single source of truth for the
    formula, matching the desktop app's own design principle exactly.
    """
    __tablename__ = "employee_summaries"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    emp_no = Column(String, nullable=False, index=True)
    emp_name = Column(String, default="")
    trade = Column(String, default="")
    month_year = Column(String, nullable=False, index=True)
    total_salary = Column(Float, default=0.0)
    present_days = Column(Float, default=0.0)
    absent_days = Column(Float, default=0.0)
    sick_days = Column(Float, default=0.0)
    medical_days = Column(Float, default=0.0)
    friday_days = Column(Float, default=0.0)
    # A paid rest day, treated exactly as Friday is: it counts toward
    # the salary component and is never deducted.
    sunday_days = Column(Float, default=0.0)
    holiday_days = Column(Float, default=0.0)
    leave_days = Column(Float, default=0.0)
    # Days after the man left. Unpaid and never deducted - he simply
    # was not employed, which is not the same as failing to turn up.
    terminated_days = Column(Float, default=0.0)
    ot_hours = Column(Float, default=0.0)
    bh_hours = Column(Float, default=0.0)
    basic_pay_input = Column(Float, default=0.0)
    total_salary_component = Column(Float, default=0.0)
    deduction = Column(Float, default=0.0)
    ot_amount = Column(Float, default=0.0)
    bh_amount = Column(Float, default=0.0)
    allowances = Column(Float, default=0.0)
    other_deduction = Column(Float, default=0.0)
    final_salary = Column(Float, default=0.0)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    employee = relationship("Employee", back_populates="summaries")
    # Loaded with the cards in one query ("selectin"), not one query a card -
    # a cycle's 80 cards used to cost 80 extra trips to the database.
    adjustments = relationship("SalaryAdjustment", back_populates="summary", cascade="all, delete-orphan",
                               lazy="selectin")

    def adjusted_final_salary(self):
        """final_salary plus/minus every adjustment on this cycle's
        summary - the same calculation done inline everywhere else in
        the app (Reports preview, Salary Adjustments totals, exports),
        exposed as a method here so the Report Builder's generic
        aggregation engine (build_custom_report) can call it uniformly
        alongside plain columns like final_salary."""
        total = self.final_salary + sum(
            -a.amount if a.is_deduction else a.amount for a in self.adjustments
        )
        # November 2026 on what is paid is a whole dirham (owner, 28/11/2026) - the same rule as
        # services.adjusted_final_salary, so reports and the pay screens never differ
        import payroll_cycle as _pc
        if _pc.exact_fils(self.month_year or ""):
            return _pc.dirham(round(total, 2))
        return total

    __table_args__ = (
        UniqueConstraint("emp_no", "month_year", name="uix_emp_cycle"),
    )


class SalaryAdjustment(Base):
    __tablename__ = "salary_adjustments"
    id = Column(Integer, primary_key=True)
    summary_id = Column(Integer, ForeignKey("employee_summaries.id"), nullable=False, index=True)
    description = Column(String, nullable=False)
    amount = Column(Float, nullable=False)
    is_deduction = Column(Boolean, default=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    summary = relationship("EmployeeSummary", back_populates="adjustments")


class AuditLog(Base):
    """
    A lightweight, append-only record of who changed what and when -
    something the single-user desktop app never needed, but a
    multi-staff web app genuinely does. Not used to gate or block
    anything, purely for visibility if a figure is ever questioned
    later.
    """
    __tablename__ = "audit_log"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    action = Column(String, nullable=False, index=True)  # e.g. "save_attendance", "add_adjustment"
    details = Column(Text, default="")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class Backup(Base):
    """
    Stores full-database snapshots (as JSON text) so previous backups
    stay available to download or restore from later, not just at the
    moment they were taken. trigger is 'manual' (someone clicked the
    button) or 'auto' (created automatically once per calendar month).
    """
    __tablename__ = "backups"
    id = Column(Integer, primary_key=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    trigger = Column(String, nullable=False, default="manual")
    data = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ---------------------------------------------------------------------
# STORE / INVENTORY
# ---------------------------------------------------------------------
class Supplier(Base):
    """
    Who the company buys from. Built up as the store keeper works rather
    than typed into a separate master screen first: the first delivery
    from "Al Raha Trading" creates the record, and every later mention
    finds it again and fills in the phone number and contact person.

    name_key holds the name folded to lower case with punctuation and
    spacing stripped, so "AL RAHA TRADING", "Al Raha Trading" and
    "al-raha  trading" are recognised as one supplier instead of three.
    """
    __tablename__ = "suppliers"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    name_key = Column(String, unique=True, index=True, nullable=False)
    contact_person = Column(String, default="")
    phone = Column(String, default="")
    # Everything a purchase order needs printed on it. Kept on the
    # supplier so it is typed once and fetched every time after - the
    # TRN especially, which nobody remembers and everybody mistypes.
    trn = Column(String, default="")
    address = Column(Text, default="")
    email = Column(String, default="")
    payment_terms = Column(String, default="")
    notes = Column(Text, default="")
    active = Column(Boolean, default=True)
    # The portal is the master list; Zoho gets a copy. zoho_id is the Zoho
    # vendor it is linked to - changes here are copied there.
    zoho_id = Column(String, default="")
    zoho_err = Column(String, default="")
    # Deleted from Purchasing > Suppliers while records still use it (31 Oct 2026, owner: "no need to merge -
    # whatever in the past is ok"): the row is kept so past LPOs, requests, reports, Zoho links and PDFs stay
    # exactly as they are, but it is off the list and out of every supplier picker. Empty = on the list.
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class HireReturn(Base):
    """
    The paper that goes with the lorry when hired material goes back.

    A hire is only ever settled at the trader's gate, and settled once:
    what was on hire, what is physically going back, and what is not
    coming back at all. Without a document both sides signed, the
    argument happens weeks later against an invoice, with nothing to put
    against it but memory - which is how a shortage of four becomes a
    claim for twelve.

    status walks the journey of the paper itself:
      draft     - being prepared, nothing has left the yard
      issued    - printed and gone with the driver
      confirmed - signed by the trader and back with us. ONLY at this
                  point does the stock move, because until the trader
                  has signed, the material is still ours to account for.
      cancelled - abandoned; the numbering keeps the gap
    """
    __tablename__ = "hire_returns"

    id = Column(Integer, primary_key=True)
    ref = Column(String, unique=True, nullable=False, index=True)    # RN-0001
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True, index=True)
    supplier_name = Column(String, default="")      # as printed, even if renamed later
    return_date = Column(Date, nullable=False, index=True)
    # Where it is going back from - the yard, or straight off a site.
    from_location = Column(String, default="")
    driver = Column(String, default="")
    vehicle = Column(String, default="")
    status = Column(String, default="draft", index=True)
    notes = Column(Text, default="")
    # Filled when the signed copy comes back, so the register can show
    # at a glance which returns are still unacknowledged.
    received_by = Column(String, default="")        # who signed at the trader's end
    confirmed_on = Column(Date, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    lines = relationship("HireReturnLine", back_populates="ret",
                         cascade="all, delete-orphan", order_by="HireReturnLine.id")
    supplier = relationship("Supplier")


class HireReturnLine(Base):
    """
    One material on a return note.

    Three quantities, because three is what an argument needs: what was
    on hire, what is going back on this lorry, and what is not coming
    back. They do not have to add up - a partial return leaves the rest
    on hire, which is normal and should not look like a loss.

    qty_short is the only figure that costs money, so it carries a
    reason: lost, damaged, or still standing on a site.
    """
    __tablename__ = "hire_return_lines"

    id = Column(Integer, primary_key=True)
    return_id = Column(Integer, ForeignKey("hire_returns.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("store_items.id"), nullable=True, index=True)
    description = Column(String, default="")        # as printed
    unit = Column(String, default="pcs")
    qty_on_hire = Column(Float, default=0.0)        # the position when the note was written
    qty_returned = Column(Float, default=0.0)       # physically going back
    qty_short = Column(Float, default=0.0)          # not coming back at all
    short_reason = Column(String, default="")       # lost | damaged | on site
    notes = Column(String, default="")

    ret = relationship("HireReturn", back_populates="lines")
    item = relationship("StoreItem")


class PurchaseOrder(Base):
    """A local purchase order - the paper the supplier works from.

    Raised from the approved lines of a material request, or on its own
    when the office buys something nobody asked for through the system.
    One per supplier: a request split across two traders becomes two
    orders, which is how the office already works.

    Every line's rate is kept for good, because the rate history is the
    point - it is what stops the same cement being bought at 16.00 one
    week and 16.50 the next without anyone noticing.
    """
    __tablename__ = "purchase_orders"

    id = Column(Integer, primary_key=True)
    po_no = Column(Integer, unique=True, nullable=False, index=True)   # 20260100
    ref = Column(String, unique=True, nullable=False, index=True)      # IC/LPO/20260100
    order_date = Column(Date, nullable=False)
    terms = Column(String, default="Due on Receipt")
    delivery_date = Column(Date, nullable=True)
    delivery_note = Column(String, default="")       # "As per site requirement" - printed in place of the date
    supplier_ref = Column(String, default="")        # the trader's own quote number

    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True)
    supplier_name = Column(String, default="")       # as printed, even if the record is renamed later
    supplier_address = Column(Text, default="")
    supplier_trn = Column(String, default="")
    # The vendor block as it was on the day. A trader's man moves on and
    # his number changes; an order raised last March must still show who
    # was rung about it, so these are copied onto the order rather than
    # read live off the supplier record every time it is printed.
    supplier_email = Column(String, default="")      # printed in the vendor block
    supplier_contact = Column(String, default="")    # their man, not ours
    supplier_phone = Column(String, default="")      # their number, not ours

    request_id = Column(Integer, ForeignKey("material_requests.id"), nullable=True, index=True)
    plot_no = Column(String, default="")
    contact_person = Column(String, default="")
    mobile = Column(String, default="")
    email = Column(String, default="purchase@infinia.ae")
    job_scope = Column(String, default="")
    project_location = Column(String, default="")

    discount_pct = Column(Float, default=0.0)
    tax_pct = Column(Float, default=5.0)
    # Round off (like Zoho's "Adjustment"): a few fils added to or taken off the total so the LPO comes to the
    # supplier's invoice exactly (13,660.50 -> 13,661.00). -0.99 to +0.99, no VAT on it; 0 / empty = none.
    round_off = Column(Float, default=0.0, nullable=True)
    notes = Column(Text, default="")
    terms_text = Column(Text, default="")
    status = Column(String, default="issued")        # issued | cancelled
    zoho_account = Column(String, default="")        # the Zoho account its lines are booked to (the bill takes it)
    zoho_status = Column(String, default="")         # "" | sending | sent | changed
    zoho_id = Column(String, default="")
    zoho_err = Column(String, default="")
    # Cancelled: why, when and by whom - printed in the register and told to accounts
    cancel_reason = Column(String, default="")
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(Integer, nullable=True)
    # What accounts are told about an LPO already in Zoho that was changed or cancelled here:
    # JSON {"items": [{"kind", "when", "who", "changes": [...], "zoho": "..."}], "seen": false}
    acc_note = Column(Text, default="")
    # The request lines this LPO was raised for (",12,15,"), so a cancel finds them for sure
    request_line_ids = Column(String, default="")
    # Combined LPO: one order from one supplier, items for different sites. Each line says who pays
    # (PurchaseOrderLine.cost_to) - for accounts and site costs only, never printed on the LPO.
    combined = Column(Boolean, default=False)
    # The purchaser's check of the supplier's bill (31 Oct 2026, questionnaire Q14): the bill's number, date and
    # amount as printed on it, and the tick "checked against the LPO and the delivery note" - before the chief
    # accountant books it. Nothing here changes the LPO's own figures. (No column defaults: nothing is written
    # to the existing rows when the columns are added.)
    bill_no = Column(String, nullable=True)
    bill_date = Column(Date, nullable=True)
    bill_amount = Column(Float, nullable=True)
    bill_checked = Column(Boolean, nullable=True)
    bill_checked_by = Column(Integer, nullable=True)
    bill_checked_at = Column(DateTime(timezone=True), nullable=True)
    bill_note = Column(String, nullable=True)
    # A revision (IC/LPO/20260150R1) replaces the order before it: the older one is cancelled everywhere and
    # names the revision that took its place.
    superseded_by = Column(String, nullable=True)
    # A rental LPO (01 Nov 2026, owner: "if any items are rental ... it must be under rental"): what comes on it is
    # the supplier's, booked into Rentals under a Rental material - never our own stock. None = decided by the
    # supplier (one we rent from, or whose LPO materials are Rentals materials) and shown ticked on the LPO;
    # True / False = ticked or unticked by hand. (No default: nothing is written to the existing rows.)
    # Why only part came (2 Nov 2026): "supplier" = the supplier sent less, "site" = the site asked to hold the
    # rest - so the tracker says which, not just "Part". Set by the store keeper with the delivery; cleared when
    # everything has come.
    part_why = Column(String, default="")
    # Open LPO (9 Nov 2026, purchaser): one order for the whole project at agreed rates - the rates print, every
    # amount and the total are 0 (each delivery comes on an LPO of its own at these rates). Prints "OPEN LPO".
    open_lpo = Column(Boolean, nullable=True)
    part_note = Column(String, default="")
    rental = Column(Boolean, nullable=True)
    # Under review (27/11/2026): a new LPO waits here until the purchaser marks it approved (the approval itself is
    # given on WhatsApp). Until then the store is not told it is ordered or from whom. Empty = approved (every LPO
    # from before this was kept).
    under_review = Column(Boolean, nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    approved_by = Column(Integer, nullable=True)

    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    lines = relationship("PurchaseOrderLine", back_populates="order",
                         cascade="all, delete-orphan", order_by="PurchaseOrderLine.id")
    supplier = relationship("Supplier")


class PurchaseOrderLine(Base):
    """One material on an order, with the rate actually paid."""
    __tablename__ = "purchase_order_lines"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("purchase_orders.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("store_items.id"), nullable=True, index=True)
    description = Column(String, default="")         # as printed
    description2 = Column(String, default="")        # the small second line: "price/week"
    qty = Column(Float, default=0.0)
    unit = Column(String, default="")
    rate = Column(Float, default=0.0)
    cost_to = Column(String, default="")             # combined LPO only: "STORE" or a site code - not printed
    tax_pct = Column(Float, default=5.0)
    # A service (pump, temperature control, transport, installation, printing, charges): never stock - its cost
    # is the LPO's site's. None = decided by the words and the material's type; True / False = ticked on the LPO.
    service = Column(Boolean, nullable=True)
    bold = Column(Boolean, default=False)            # the material name printed bold on the LPO (5 Nov 2026)
    style = Column(String, default="")              # its look: "b i u" and a colour (red / blue / green), e.g. "b u red"
    description_fmt = Column(String, default="")    # the name with words picked out (**Pitbull** PB-7051) - printed only;
                                                    # description stays the plain name (stock, lists)

    order = relationship("PurchaseOrder", back_populates="lines")
    item = relationship("StoreItem")


class StoreItem(Base):
    """
    A material or tool the store holds. item_type drives the whole
    behaviour downstream:
      'consumable' - cement, sand, nails. Issued to a site and gone;
                     stock only ever goes down when issued.
      'returnable' - drills, ladders, scaffolding. Issued to a site and
                     expected back, so the quantity currently out is
                     tracked and can be returned to the central store.
    Stock is never stored on this row - it is derived from movements, so
    the ledger and the balance can never disagree.
    """
    __tablename__ = "store_items"
    id = Column(Integer, primary_key=True)
    code = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=False)
    category = Column(String, default="")
    unit = Column(String, default="pcs")          # bags, m, pcs, kg...
    # consumable | returnable | asset | rental
    #   asset  - owned equipment tracked individually (mixer, generator)
    #   rental - hired in from a supplier, so it has a daily/monthly rate
    #            and a date it must go back, and never counts as owned stock
    item_type = Column(String, default="consumable")
    reorder_level = Column(Float, default=0.0)
    # Rental-only fields, ignored for other types
    rental_supplier = Column(String, default="")
    rental_rate = Column(Float, default=0.0)
    rental_period = Column(String, default="day")     # day | week | month
    rental_start = Column(Date, nullable=True)
    rental_due = Column(Date, nullable=True)
    # A rough market price for a material never bought through an LPO,
    # so what went to a site can still be costed. Shown as an estimate;
    # any real LPO or receipt price always wins over it.
    est_price = Column(Float, default=0.0)
    est_source = Column(String, default="")
    est_on = Column(Date, nullable=True)
    notes = Column(Text, default="")
    active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class StoreMovement(Base):
    """
    Every stock change, as an append-only ledger. Current stock is the
    sum of these rather than a stored number, so there is one source of
    truth and no chance of a balance drifting away from its history.

    kind:
      'in'          - received into the central store (purchase/delivery)
      'out'         - issued from central store to a site
      'return'      - returnable item coming back from a site
      'adjust'      - correction after a stock count (qty may be negative)
      'transfer'    - moved between two sites
      'lost'        - written off where it stood: lost or damaged
      'hire_return' - hired material handed back to the trader it came
                      from, so it leaves our books entirely rather than
                      moving to another location of ours
    location is where the stock ENDS UP; from_location is where it came
    from (used by 'out', 'return' and 'transfer').
    """
    __tablename__ = "store_movements"
    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey("store_items.id"), nullable=False, index=True)
    kind = Column(String, nullable=False, index=True)
    qty = Column(Float, nullable=False, default=0.0)
    from_location = Column(String, default="")     # "" = central store
    location = Column(String, default="")          # "" = central store
    incharge = Column(String, default="")          # who took responsibility
    # WHOSE this stock is, which is a different question from who it was
    # bought from. Empty means ours. A supplier here means the quantity
    # is hired in from that trader and has to go back to him - the same
    # scaffold standard can stand in the yard under both, and without
    # this column the two are indistinguishable, which is how hired kit
    # gets lost in the owned pile and argued over on return.
    owner_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True, index=True)
    supplier = Column(String, default="")
    unit_cost = Column(Float, default=0.0)
    reference = Column(String, default="")         # DO / invoice number
    notes = Column(Text, default="")
    # On a return: the state it came back in - good, damaged, incomplete.
    condition = Column(String, default="")
    moved_on = Column(Date, nullable=False, index=True)
    # A delivery recorded against a material request - so the request can
    # show what arrived, when, on which DO, and who took it in.
    request_id = Column(Integer, nullable=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    item = relationship("StoreItem")


class MaterialRequest(Base):
    """
    A request from the store keeper to the office for materials to be
    ordered. The office orders in their own system; this tracks what was
    asked for, what was approved, and what has actually arrived, so the
    store keeper can see what is still outstanding.

    status walks the real-life path a request takes:
      pending    - sent by the store keeper, office hasn't looked yet
      approved   - office agrees to buy it
      arranging  - office is getting quotes / choosing a supplier
      lpo_sent   - purchase order raised with the supplier
      partial    - some of it has arrived
      delivered  - everything has arrived at the store
      closed     - finished and filed away
      rejected   - office declined
    """
    __tablename__ = "material_requests"
    id = Column(Integer, primary_key=True)
    ref = Column(String, unique=True, nullable=False, index=True)   # MR-0001
    site = Column(String, default="")
    requested_by = Column(String, default="")
    needed_by = Column(Date, nullable=True)
    urgency = Column(String, default="normal")      # low | normal | urgent
    status = Column(String, default="pending", index=True)
    notes = Column(Text, default="")
    office_remark = Column(Text, default="")
    # Who the office ordered it from, captured at "mark as ordered", so
    # the keeper chasing a late delivery has a name and a number in
    # front of them instead of asking the office who bought it.
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True)
    expected_on = Column(Date, nullable=True)
    # Made by an LPO raised without a request (or for its extra lines): the order is chased and received
    # through it. It follows the LPO - edited with it, closed when the LPO is cancelled.
    lpo_id = Column(Integer, nullable=True, index=True)
    requested_on = Column(Date, nullable=False, index=True)
    closed_on = Column(Date, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    lines = relationship("MaterialRequestLine", back_populates="request",
                          cascade="all, delete-orphan")
    supplier = relationship("Supplier")


class MaterialRequestLine(Base):
    """
    One material on a request. qty_received is filled as deliveries come
    in, so outstanding = qty_requested - qty_received and a request can
    sit at 'partial' honestly rather than being all-or-nothing.
    """
    __tablename__ = "material_request_lines"
    id = Column(Integer, primary_key=True)
    request_id = Column(Integer, ForeignKey("material_requests.id"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("store_items.id"), nullable=True)
    description = Column(String, default="")     # free text if not a known item
    qty_requested = Column(Float, nullable=False, default=0.0)
    qty_approved = Column(Float, default=0.0)
    qty_received = Column(Float, default=0.0)
    unit = Column(String, default="pcs")
    est_cost = Column(Float, default=0.0)
    # The office often splits one request across traders on price: the
    # cement from one, the rebar from another. Supplier therefore lives
    # on the line, and the request-level supplier is just a shortcut for
    # the common case where every line went to the same place.
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True)
    # The office prices a request line by line and may turn down one
    # material while approving the rest - so a decision belongs on the
    # line, not only on the request.
    status = Column(String, default="pending")   # pending | approved | rejected
    reject_reason = Column(String, default="")
    notes = Column(Text, default="")
    # What the material is actually for - the office needs this to judge
    # whether to order, and it stops "200 bags of cement" arriving with
    # nobody remembering which job it was for.
    purpose = Column(String, default="")
    # How it was bought when no LPO was raised: "petty" = paid from petty cash (owner, 31 Oct 2026), and the
    # petty cash bill line it was paid on when known. No LPO cost is made up for it.
    source = Column(String, nullable=True)
    petty_cash_id = Column(Integer, nullable=True)
    # What the store asked for, as it asked (12 Nov 2026): kept when the line is made and never changed - the line
    # itself may later take the LPO's material (renamed on the order) or a smaller approved quantity, but the
    # Requests register still shows what was asked next to what was ordered and what came.
    asked_name = Column(String, nullable=True)
    asked_qty = Column(Float, nullable=True)

    request = relationship("MaterialRequest", back_populates="lines")
    item = relationship("StoreItem")
    supplier = relationship("Supplier")


def _keep_what_was_asked(mapper, connection, target):
    if target.asked_name is None:
        name = (target.description or "").strip()
        if not name and target.item_id:
            r = connection.execute(StoreItem.__table__.select().where(StoreItem.__table__.c.id == target.item_id)).first()
            name = (r.name if r else "") or ""
        target.asked_name = name
    if target.asked_qty is None:
        target.asked_qty = target.qty_requested


from sqlalchemy import event as _event  # noqa: E402
_event.listen(MaterialRequestLine, "before_insert", _keep_what_was_asked)


# ======================================================================
# OFFICE HR & PAYROLL
# ======================================================================
# The labour side of this app pays men by the day, from attendance.
# Office staff are paid a monthly figure and only the exceptions are
# entered - a day missed, a taxi bill, a loan instalment. Both kinds of
# worker are the same Employee row: a man promoted from labourer to
# storekeeper keeps his joining date, his service and his loan balance
# instead of being entered again with the gratuity clock restarted.


class Company(Base):
    """One of the companies the group employs through.

    Infinia and Prime Infinia today, more to come. Each pays its own
    people, files its own WPS and prints its own letterhead, so this is
    a record rather than a switch between two names in code.
    """
    __tablename__ = "companies"
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)      # INFINIA CONTRACTING L.L.C.
    short_name = Column(String, default="")                 # Infinia
    code_prefix = Column(String, default="")                # IC -> IC001
    trn = Column(String, default="")
    wps_id = Column(String, default="")                     # MOHRE establishment id
    address = Column(Text, default="")
    active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class SalaryChange(Base):
    """A joining figure or an increment, with the split it landed on.

    Gratuity is calculated on the basic in force when a man leaves, so
    an increment that touches basic revalues every year already served.
    Keeping each change means the figure can be explained rather than
    only asserted, and an increment agreed for a future month can sit
    here until its cycle arrives.
    """
    __tablename__ = "salary_changes"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    effective_on = Column(Date, nullable=False, index=True)
    kind = Column(String, default="increment")     # joining | increment | correction
    basic = Column(Float, default=0.0)             # after this change
    allowance = Column(Float, default=0.0)         # after this change
    amount = Column(Float, default=0.0)            # the rise itself
    reason = Column(String, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("Employee")


class EmployeeDocument(Base):
    """A document that expires, and the date it does.

    The visa, the Emirates ID, the labour card, the passport. A missed
    renewal is a fine and a man who cannot work, and it is the labour
    force - seventy-odd men - where most of that risk sits. Renewing
    means changing the expiry date here, so the warning list can never
    disagree with what was actually renewed.
    """
    __tablename__ = "employee_documents"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    kind = Column(String, nullable=False, index=True)   # eid | visa | passport | labour_card | insurance
    number = Column(String, default="")
    issued_on = Column(Date, nullable=True)
    expires_on = Column(Date, nullable=True, index=True)
    notes = Column(Text, default="")
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("Employee")


class StaffLoan(Base):
    """Money lent to a worker, and what is left of it.

    The balance is never stored: it is the amount lent less everything
    recovered, so the ledger and the balance cannot drift apart. On the
    day somebody leaves, what is outstanding settles against the
    gratuity - which is the moment this has to be right.
    """
    __tablename__ = "staff_loans"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)
    taken_on = Column(Date, nullable=False)
    terms = Column(String, default="")             # "Monthly 500 reimbursement"
    instalment = Column(Float, default=0.0)        # what the run proposes each cycle
    closed = Column(Boolean, default=False)
    notes = Column(Text, default="")
    # Where the money came from, so it goes to Zoho's Employee Advance once:
    # ADCB, Cash, or "petty" (paid out of a petty cash book - it goes to
    # Zoho with that book's line, not again from here).
    paid_from = Column(String, default="")
    zoho_status = Column(String, default="")
    zoho_id = Column(String, default="")
    zoho_err = Column(String, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("Employee")
    repayments = relationship("LoanRepayment", back_populates="loan",
                               cascade="all, delete-orphan")


class LoanRepayment(Base):
    """One recovery against a loan - normally a payroll deduction."""
    __tablename__ = "loan_repayments"
    id = Column(Integer, primary_key=True)
    loan_id = Column(Integer, ForeignKey("staff_loans.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)
    paid_on = Column(Date, nullable=False)
    month_year = Column(String, default="", index=True)    # the cycle it came off
    source = Column(String, default="payroll")             # payroll | cash | settlement
    notes = Column(String, default="")

    loan = relationship("StaffLoan", back_populates="repayments")


class StaffLeave(Base):
    """A day or half-day somebody was not at work.

    Whether it costs the man money is a judgement - a sick day with a
    certificate is paid, one without may not be - so the register
    records what happened and the payroll run proposes the deduction
    from it. Unpaid days are also the ones that do not count towards
    gratuity, which is the other reason this is kept rather than
    remembered.
    """
    __tablename__ = "staff_leave"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    on_date = Column(Date, nullable=False, index=True)
    portion = Column(Float, default=1.0)           # 1.0 a day, 0.5 a half day
    reason = Column(String, default="")            # sick | annual | unpaid | company
    paid = Column(Boolean, default=True)           # paid: no deduction, counts as service
    certificate = Column(Boolean, default=False)
    notes = Column(String, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # What kind of day off it was. The kind decides whether it is paid:
    # absent, unpaid leave and vacation cost the day; a company holiday
    # or other paid leave costs nothing; a sick day is paid up to one a
    # month and the rest count as absent.
    kind = Column(String, nullable=True)           # absent|sick|vacation|unpaid|holiday|paid_leave
    # "auto" follows the rule above. "paid" / "unpaid" is the accountant
    # overriding it for this entry. No default on purpose: rows from
    # before this existed are given the decision they were actually
    # paid on, so a signed month does not change.
    pay_rule = Column(String, nullable=True)
    # A range of days entered once - a week's vacation - shares a batch,
    # so it is shown, edited and removed as the one entry it was.
    batch = Column(String, nullable=True, index=True)

    employee = relationship("Employee")


class PayItem(Base):
    """An addition to or a deduction from one person's month.

    Taxi bills, a fee paid on his behalf, leave salary, an air ticket -
    or an ILOE premium, a fine, an advance recovered. Entered here, once,
    and the salary cycle for that month picks them up by itself.
    """
    __tablename__ = "pay_items"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    month_year = Column(String, nullable=False, index=True)    # "September 2026"
    direction = Column(String, nullable=False)                 # add | deduct
    category = Column(String, nullable=False)                  # taxi | leave_salary | iloe | ...
    amount = Column(Float, nullable=False)
    on_date = Column(Date, nullable=True)
    notes = Column(String, default="")
    # Set when the item was raised by something else - a vacation's
    # leave salary - so it follows that entry when it is changed.
    source = Column(String, default="")                        # "" | leave:<batch>
    # Leave salary paid instead of leave (10/12/2026): the leave days it pays for - they come off the leave
    # balance, so the final settlement does not pay them again. 0 for everything else.
    leave_days = Column(Float, default=0.0)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("Employee")


class PayrollRun(Base):
    """One company's office payroll for one cycle.

    Approving it locks the figures. After that a correction is a
    recorded amendment rather than a quiet edit, which is what stops
    two documents covering the same month disagreeing.
    """
    __tablename__ = "payroll_runs"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), nullable=True, index=True)
    month_year = Column(String, nullable=False, index=True)     # "August 2026"
    group = Column(String, default="staff")        # staff | local - printed separately
    status = Column(String, default="draft")       # draft | approved
    notes = Column(Text, default="")
    approved_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_on = Column(Date, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    company = relationship("Company")
    lines = relationship("PayrollLine", back_populates="run", cascade="all, delete-orphan")


class PayrollLine(Base):
    """One worker's month.

    Net = fixed - deduction - loan + allowance + leave salary + pension.
    The basic and allowance behind the fixed figure are copied onto the
    line as they stood, so a statement reprinted next year still shows
    the month as it was rather than as the staff record is today.
    """
    __tablename__ = "payroll_lines"
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("payroll_runs.id"), nullable=False, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)

    basic = Column(Float, default=0.0)             # as it stood that month
    allowance = Column(Float, default=0.0)
    fixed_salary = Column(Float, default=0.0)      # basic + allowance
    # The accountant typed over the proposed instalment or remark, so a
    # refresh of the draft keeps his figure instead of the proposal.
    loan_edited = Column(Boolean, default=False)
    remark_edited = Column(Boolean, default=False)
    # Not being paid on this cycle - away on vacation, say - so left off
    # the totals and the statement, and picked up again next month.
    held = Column(Boolean, default=False)

    deduction = Column(Float, default=0.0)         # absence and unpaid leave
    deduction_note = Column(String, default="")
    statutory = Column(Float, default=0.0)         # ILOE, SOE and the like
    other_allowance = Column(Float, default=0.0)   # taxi, bills, reimbursements
    loan_deduction = Column(Float, default=0.0)
    leave_salary = Column(Float, default=0.0)
    air_ticket = Column(Float, default=0.0)
    pension = Column(Float, default=0.0)           # GPSSA, for nationals
    net_pay = Column(Float, default=0.0)
    remarks = Column(String, default="")

    run = relationship("PayrollRun", back_populates="lines")
    employee = relationship("Employee")


# ---------------------------------------------------------------------
# PEOPLE - the HR file kept beside the employee record
#
# Built on its own page first (temporary/Infinia/people.html) so it can
# be tried without touching the screens the office uses every day. The
# rule that makes that safe: nothing here copies a record. A person is
# still one row in `employees`; what the app never kept about him -
# passport, contacts, contract, housing - sits in one row here, keyed to
# that employee. Both pages read and write the same employee row, so
# there is nothing to merge when the page moves into the main app.
# ---------------------------------------------------------------------
class PeopleProfile(Base):
    __tablename__ = "people_profiles"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, unique=True, index=True)
    # Which register tab he is on. Empty means worked out from the
    # employee record (labour / office / local); set only to put a
    # maid or a driver on the household tab.
    group = Column(String, default="")             # "" | labour | office | local | household

    # Identity
    date_of_birth = Column(Date, nullable=True)
    gender = Column(String, default="")
    nationality = Column(String, default="")
    marital_status = Column(String, default="")
    religion = Column(String, default="")
    blood_group = Column(String, default="")
    mobile = Column(String, default="")
    personal_email = Column(String, default="")
    work_email = Column(String, default="")
    uae_address = Column(String, default="")
    home_address = Column(String, default="")
    home_phone = Column(String, default="")
    emergency_name = Column(String, default="")
    emergency_relation = Column(String, default="")
    emergency_phone = Column(String, default="")

    # Employment
    department = Column(String, default="")
    reports_to = Column(String, default="")
    employment_type = Column(String, default="")   # limited | unlimited | part-time
    contract_no = Column(String, default="")
    contract_expiry = Column(Date, nullable=True)
    mohre_no = Column(String, default="")
    leaving_reason = Column(String, default="")
    rehire = Column(String, default="")            # "" | yes | no

    # Pay extras (the figures themselves stay on the employee record)
    bank_name = Column(String, default="")
    iloe = Column(String, default="")

    # Housing and transport
    accommodation = Column(String, default="")
    room = Column(String, default="")
    transport = Column(String, default="")

    # Leave. The rule comes from the group - labour 60 days after two
    # years, everyone else 30 days a year - unless a contract says
    # otherwise, in which case it is written here.
    leave_days = Column(Float, nullable=True)      # days per period, blank = group rule
    leave_months = Column(Integer, nullable=True)  # period in months, blank = group rule
    leave_opening = Column(Float, default=0.0)     # balance carried in from before the app
    leave_opening_on = Column(Date, nullable=True) # the day that opening balance stood
    leave_paid_before = Column(Float, default=0.0) # leave days paid as leave salary before the app (10/12/2026)
    ticket_every_years = Column(Integer, default=2)
    last_ticket_on = Column(Date, nullable=True)

    notes = Column(Text, default="")
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("Employee")


class LeaveRecord(Base):
    """A spell of leave - annual, sick, emergency - as the office keeps
    it: when he went, when he is due back or came back, the days
    approved, who approved it. One row per spell, not per day; the
    day-by-day absence register is separate."""
    __tablename__ = "leave_records"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    leave_type = Column(String, default="annual")    # annual | sick | emergency | unpaid | other
    leave_on = Column(Date, nullable=True)           # date of leave
    return_on = Column(Date, nullable=True)          # date of return (due back, or came back)
    approved_days = Column(Integer, nullable=True)
    status = Column(String, default="pending")       # pending | approved | returned | cancelled
    approved_by = Column(String, default="")
    remark = Column(String, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    employee = relationship("Employee")


class BirthdayContact(Base):
    """Someone whose birthday the office remembers who is not on a staff
    register - a client, a client's family. Staff birthdays come from the
    date of birth on their own file."""
    __tablename__ = "birthday_contacts"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    relation = Column(String, default="Client")     # Client | Wife of client | Son of client ...
    project_no = Column(String, default="")
    date_of_birth = Column(Date, nullable=True)
    active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PeopleAsset(Base):
    """Something handed to a person that comes back when he leaves."""
    __tablename__ = "people_assets"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    item = Column(String, nullable=False)
    tag = Column(String, default="")
    issued_on = Column(Date, nullable=True)
    returned_on = Column(Date, nullable=True)
    condition = Column(String, default="")
    notes = Column(String, default="")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("Employee")


class AccessRole(Base):
    """A named set of rights - Assistant Accountant, Store Keeper.

    A login given a role gets the role's screens written into its own
    permissions column, the same column the app has always read. So a
    role is a convenience for setting many logins alike; the app's
    checks are unchanged, and a login keeps working exactly as set even
    if the role is later deleted.
    """
    __tablename__ = "access_roles"
    id = Column(Integer, primary_key=True)
    # Notifications this role may receive (comma-separated kinds).
    # NULL = not set yet: everything its rights allow, as before.
    notif = Column(Text, nullable=True)
    name = Column(String, unique=True, nullable=False)
    screens = Column(Text, default="")             # comma-separated, like users.permissions
    notes = Column(String, default="")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PettyCash(Base):
    """One line of the petty cash register: cash received from the
    office, or a bill paid out of it on site. The balance is never
    stored - it is everything received less everything paid, in date
    order - so it cannot drift from the lines."""
    __tablename__ = "petty_cash"
    id = Column(Integer, primary_key=True)
    # Which cash box: site (the store keeper's), pro or office - each
    # with its own right, so one holder never sees another's box.
    book = Column(String, default="site", index=True)
    on_date = Column(Date, nullable=False, index=True)
    description = Column(String, default="")
    supplier = Column(String, default="")
    site = Column(String, default="")
    received = Column(Float, default=0.0)
    paid = Column(Float, default=0.0)
    # Zoho: a bill with VAT on it carries the supplier's TRN (needed to
    # claim the VAT). The chief accountant picks the Zoho account and
    # approves; the line then goes to Zoho once, never typed there again.
    #   zoho_status: "" waiting | approved | sent | changed (edited after
    #   it went) | inzoho (was already typed in Zoho before the link)
    vat = Column(Boolean, default=False)
    trn = Column(String, default="")
    zoho_account = Column(String, default="")
    receipt_no = Column(String, default="")       # the receipt's own number, shown in Zoho's description
    vat_claim = Column(String, default="")        # "claim" (5%) | "zero" (not claimable) - the chief accountant's call per bill
    splits = Column(Text, default="")             # JSON [{"account":..., "amount":...}] - one receipt over several cost heads
    zoho_todo = Column(String, default="")        # "supplier" - sent without its Zoho vendor; add it in Zoho
    # Send to Zoho: an expense (zoho_account) or a Payment Made to a supplier (zoho_kind "payment"), set
    # against one of his open bills in Zoho - the supplier and bill the chief accountant picked.
    zoho_kind = Column(String, default="")        # "" / "expense" | "payment"
    zoho_vendor_id = Column(String, default="")
    zoho_vendor = Column(String, default="")
    zoho_bill_id = Column(String, default="")
    zoho_bill_no = Column(String, default="")
    # Supplier advance, confirmed by the chief accountant: "advance" (Send Anyway - no open bill, the whole
    # payment stays on account) | "excess" (Send Excess - the bill's balance applied, the rest on account).
    zoho_advance = Column(String, default="")
    zoho_status = Column(String, default="")
    zoho_ref = Column(String, default="")
    zoho_id = Column(String, default="")      # "expense:<id>", "journal:<id>", "banktransaction:<id>"
    zoho_err = Column(String, default="")     # Zoho's refusal, kept to retry; or why it was cancelled
    approved_by = Column(Integer, nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    # PRO book: the visa file this cost belongs to, and the stage it paid
    # for (Entry permit, Medical test ...). See VisaFile.
    visa_file_id = Column(Integer, nullable=True, index=True)
    visa_stage = Column(String, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class VisaFile(Base):
    """One visa process for one person (new visa, renewal, cancellation):
    its stages ticked as they are done, and every PRO petty cash payment
    made for it across the months. Marked completed when done; it then
    drops off the list the PRO picks from."""
    __tablename__ = "visa_files"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, nullable=True, index=True)
    emp_no = Column(String, default="")
    person = Column(String, nullable=False)
    kind = Column(String, default="new")            # new | new_out | renewal | cancel | other
    stages = Column(Text, default="[]")            # JSON list of stage names, in order
    done = Column(Text, default="[]")              # JSON list of the stages done
    started_on = Column(Date, nullable=False)
    status = Column(String, default="ongoing", index=True)   # ongoing | completed
    completed_on = Column(Date, nullable=True)
    completed_by = Column(Integer, nullable=True)
    note = Column(String, default="")
    # The one PRO petty cash line made when the visa was completed (its
    # held payments, as one total).
    posted_id = Column(Integer, nullable=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class VisaPayment(Base):
    """A payment the PRO made for a visa still in progress. Held here - not
    in petty cash - until the visa is completed; then the total goes into
    PRO petty cash as one line (and on to Zoho), and these stay as its
    breakdown."""
    __tablename__ = "visa_payments"
    id = Column(Integer, primary_key=True)
    visa_file_id = Column(Integer, nullable=False, index=True)
    on_date = Column(Date, nullable=False)
    step = Column(String, default="")
    amount = Column(Float, default=0.0)
    supplier = Column(String, default="")
    description = Column(String, default="")
    receipt_no = Column(String, default="")
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class BankEntry(Base):
    """One bank line, entered once in the portal and sent to Zoho:
    a payment to a supplier / subcontractor (against his bills), a
    direct expense, money received from a client (against invoices), a
    bank charge, or a transfer to a petty cash box. Cheques carry the
    cheque date as their date, as Zoho is kept."""
    __tablename__ = "bank_entries"
    id = Column(Integer, primary_key=True)
    bank = Column(String, default="ADCB")
    kind = Column(String, default="vendor")      # vendor | expense | customer | charge | transfer
    on_date = Column(Date, nullable=False, index=True)
    party = Column(String, default="")           # supplier / client name as in Zoho
    party_id = Column(String, default="")        # Zoho contact id
    mode = Column(String, default="Bank Transfer")   # Bank Transfer | Cheque | Credit Card | Cash
    reference = Column(String, default="")       # ADCB PHUB... or the cheque number
    docs = Column(Text, default="")              # JSON: bills / invoices paid [{id, number, amount}]
    account = Column(String, default="")         # expense: the cost head / office account; transfer: where to
    site = Column(String, default="")
    amount = Column(Float, default=0.0)
    vat = Column(Boolean, default=False)
    trn = Column(String, default="")
    vat_claim = Column(String, default="")        # "claim" | "zero" when vat is ticked
    zoho_todo = Column(String, default="")        # "supplier" - sent without its Zoho vendor
    notes = Column(String, default="")
    # A client's payment also goes on Accounts > Project payments, net of
    # VAT as that tracker is kept: the scope, the net figure and the
    # tracker line it made (kept in step when this line changes).
    scope_id = Column(Integer, nullable=True)
    net_amount = Column(Float, default=0.0)
    pp_id = Column(Integer, nullable=True)
    zoho_status = Column(String, default="")     # "" waiting | sent | cancelled
    zoho_id = Column(String, default="")
    zoho_ref = Column(String, default="")
    zoho_err = Column(String, default="")
    approved_by = Column(Integer, nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class CompanyExpiry(Base):
    """Anything else that expires - a vehicle's registration or
    insurance, the trade licence, a tenancy, an equipment certificate.
    Kept beside the people's documents, on the same screen, so one list
    shows everything coming up; the category and the document are free
    text, so a new kind needs no change to the app."""
    __tablename__ = "company_expiries"
    id = Column(Integer, primary_key=True)
    category = Column(String, default="")      # Vehicle, Trade licence, Insurance ...
    item = Column(String, default="")          # Toyota Hilux - Dubai P 12345
    kind = Column(String, default="")          # Registration (Mulkiya), Insurance ...
    number = Column(String, default="")
    issued_on = Column(Date, nullable=True)
    expires_on = Column(Date, nullable=True, index=True)
    notes = Column(Text, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Pdc(Base):
    """A post-dated cheque the company has written (or an expected
    payment such as salaries): who it is for, the cheque, the date it can
    be presented and the amount. Pending until it clears; a cancelled or
    replaced cheque is kept, marked cancelled. Admin and whoever holds
    the "pdc" right only."""
    __tablename__ = "pdcs"
    id = Column(Integer, primary_key=True)
    payee = Column(String, nullable=False, index=True)
    cheque_no = Column(String, default="")
    bank = Column(String, default="")
    cheque_date = Column(Date, nullable=False, index=True)
    # The month is known but not the day yet (an old sheet carried over):
    # cheque_date holds the 1st of that month and the screens say "date to
    # fill" until the accountant puts the real date in.
    date_tbc = Column(Boolean, default=False)
    amount = Column(Float, default=0.0)
    notes = Column(String, default="")
    status = Column(String, default="pending", index=True)   # pending | cleared | cancelled
    cleared_on = Column(Date, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())



class CampRoom(Base):
    """A room at the labour camp. Beds are numbered 1..beds; who sleeps
    where is in CampBed. Six beds a room today - changed here if a room
    changes, never below the beds in use."""
    __tablename__ = "camp_rooms"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, unique=True)   # "49"
    beds = Column(Integer, default=6)
    sort = Column(Integer, default=0)
    note = Column(String, default="")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class CampBed(Base):
    """One bed and who has it: a worker on the staff list, a guest not on
    it (typed name, shown 'no ID - check'), or a booking for a new joiner
    who has not arrived. Vacation is never stored here - it is read from
    leave records, so the bed stays his while he is away."""
    __tablename__ = "camp_beds"
    __table_args__ = (UniqueConstraint("room_id", "bed_no", name="uq_camp_bed"),)
    id = Column(Integer, primary_key=True)
    room_id = Column(Integer, ForeignKey("camp_rooms.id"), nullable=False, index=True)
    bed_no = Column(Integer, nullable=False)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=True, unique=True)
    guest_name = Column(String, default="")
    booked_name = Column(String, default="")
    booked_trade = Column(String, default="")
    booked_on = Column(Date, nullable=True)            # expected arrival
    note = Column(String, default="")
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CampMove(Base):
    """Every change at the camp, kept: who went into which bed, moved,
    left (and why), was booked. The history of a bed and of a man."""
    __tablename__ = "camp_moves"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=True, index=True)
    name = Column(String, default="")
    kind = Column(String, default="")      # in | move | out | book | unbook | room
    room = Column(String, default="")
    bed_no = Column(Integer, nullable=True)
    from_room = Column(String, default="")
    from_bed = Column(Integer, nullable=True)
    reason = Column(String, default="")
    on_date = Column(Date, nullable=True)
    by = Column(Integer, ForeignKey("users.id"), nullable=True)
    at = Column(DateTime(timezone=True), server_default=func.now())


class BankStmtUpload(Base):
    """One ADCB statement file uploaded on Accounts > Bank."""
    __tablename__ = "bank_stmt_uploads"
    id = Column(Integer, primary_key=True)
    filename = Column(String, default="")
    date_from = Column(Date, nullable=True)
    date_to = Column(Date, nullable=True)
    lines = Column(Integer, default=0)          # lines in the file
    added = Column(Integer, default=0)          # new ones (the rest were already in)
    breaks = Column(Integer, default=0)         # places the running balance does not add up
    opening = Column(Float, nullable=True)
    closing = Column(Float, nullable=True)
    uploaded_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class BankStmtLine(Base):
    """One line of the ADCB statement as the bank printed it, and the
    portal entry it was matched to - so every debit and credit is checked
    against what was entered."""
    __tablename__ = "bank_stmt_lines"
    id = Column(Integer, primary_key=True)
    bank = Column(String, default="ADCB")
    on_date = Column(Date, nullable=False, index=True)
    value_date = Column(Date, nullable=True)
    description = Column(String, default="")
    reference = Column(String, default="")
    debit = Column(Float, default=0.0)           # money out
    credit = Column(Float, default=0.0)          # money in
    balance = Column(Float, nullable=True)
    fp = Column(String, unique=True, index=True)  # the same line uploaded twice is kept once
    upload_id = Column(Integer, nullable=True, index=True)
    entry_id = Column(Integer, nullable=True, index=True)   # BankEntry it matches
    match_how = Column(String, default="")       # ref | cheque | amount | manual
    ignored = Column(Boolean, default=False)
    ignore_reason = Column(String, default="")
    matched_by = Column(Integer, nullable=True)
    note = Column(String, default="")            # the office's own wording for the line, when the bank's is cryptic
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PpeIssue(Base):
    """One handing-over of PPE (coverall, safety shoes, helmet...) to a
    worker - the register that stops it being asked for again and again.
    An issue made sooner than the item's limit carries the reason it was
    still given (damaged, wrong size, approved by...)."""
    __tablename__ = "ppe_issues"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=True, index=True)
    emp_no = Column(String, default="", index=True)    # as written, kept even if not on the staff list
    name = Column(String, default="")
    issued_on = Column(Date, nullable=False, index=True)
    item = Column(String, nullable=False, index=True)  # Coverall | Safety Shoes | Helmet | Safety Vest | Jacket ...
    size = Column(String, default="")
    qty = Column(Integer, default=1)
    condition = Column(String, default="Issued")       # Issued | Replacement | Eligible (approved, not given yet)
    site = Column(String, default="")
    instructed_by = Column(String, default="")
    remarks = Column(String, default="")
    early_reason = Column(String, default="")          # old, unused (there are no limits)
    source = Column(String, default="Store")           # Store | Office - whose stock it came out of (empty = Store)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PpeStockMove(Base):
    """PPE stock at one place (Store or Office): a count, or a delivery
    received. In hand = last count + received since - given since."""
    __tablename__ = "ppe_stock_moves"
    id = Column(Integer, primary_key=True)
    item = Column(String, nullable=False, index=True)
    location = Column(String, nullable=False, default="Store")   # Store | Office
    kind = Column(String, nullable=False)                        # count | received
    qty = Column(Integer, nullable=False, default=0)
    moved_on = Column(Date, nullable=False)
    after_issue = Column(Integer, default=0)                     # count: last issue id entered before it
    note = Column(String, default="")                            # supplier / LPO for a delivery
    # Size-wise (safety shoes, uniforms): one entry for the item ("" size,
    # the whole quantity) plus one per size, all sharing `batch`.
    size = Column(String, default="")
    batch = Column(Integer, nullable=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PpeStock(Base):
    """Stock of one PPE item: what was counted on a day; issues since then
    are taken off it."""
    __tablename__ = "ppe_stock"
    id = Column(Integer, primary_key=True)
    item = Column(String, nullable=False, unique=True)
    counted = Column(Integer, nullable=True)
    counted_on = Column(Date, nullable=True)
    reorder = Column(Integer, default=5)


class ZohoLog(Base):
    """Every change the portal makes in Zoho Books, one row each: what went
    where (from -> to), so the chief accountant can see and check it, and
    reverse it if needed. Written by zohoapi.call for every POST/PUT/DELETE."""
    __tablename__ = "zoho_log"
    id = Column(Integer, primary_key=True)
    at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    user_id = Column(Integer, nullable=True)
    source = Column(String, default="", index=True)     # petty | bank | lpo | loan | invoice | supplier | reverse | other
    item_id = Column(Integer, nullable=True, index=True)
    ref = Column(String, default="")                    # PC-12, BK-5, IC/LPO/..., LN-3
    action = Column(String, default="")                 # create | update | delete
    kind = Column(String, default="")                   # expense | journal | banktransaction | vendorpayment | ...
    zoho_id = Column(String, default="", index=True)
    number = Column(String, default="")
    on_date = Column(String, default="")
    amount = Column(Float, default=0.0)
    from_acc = Column(String, default="")
    to_acc = Column(String, default="")
    detail = Column(Text, default="")                   # JSON: project, vendor, vat, lines, description
    ok = Column(Boolean, default=True)
    error = Column(String, default="")
    reversed_at = Column(DateTime(timezone=True), nullable=True)
    reversed_by = Column(Integer, nullable=True)
    reverse_reason = Column(String, default="")


class DocTransmittal(Base):
    """Admin > Docs to office: the store keeper's list of
    papers (delivery notes and the like) sent from site to the office; the
    assistant accountant ticks each one received. Numbered DOF:005 on,
    following the paper forms."""
    __tablename__ = "doc_transmittals"
    id = Column(Integer, primary_key=True)
    no = Column(Integer, nullable=False, unique=True, index=True)
    on_date = Column(Date, nullable=False)
    from_site = Column(String, default="")
    note = Column(String, default="")
    status = Column(String, default="sent")          # sent | received | partial
    sent_by = Column(Integer, nullable=True)
    sent_at = Column(DateTime(timezone=True), server_default=func.now())
    received_by = Column(Integer, nullable=True)
    received_at = Column(DateTime(timezone=True), nullable=True)
    received_note = Column(String, default="")
    lines = relationship("DocTransmittalLine", order_by="DocTransmittalLine.sl", cascade="all, delete-orphan")


class DocTransmittalLine(Base):
    __tablename__ = "doc_transmittal_lines"
    id = Column(Integer, primary_key=True)
    transmittal_id = Column(Integer, ForeignKey("doc_transmittals.id"), nullable=False, index=True)
    sl = Column(Integer, default=1)
    description = Column(String, default="")
    dn_no = Column(String, default="")
    site = Column(String, default="")
    on_date = Column(Date, nullable=True)
    remarks = Column(String, default="")
    movement_id = Column(Integer, nullable=True)     # the delivery it came from, when picked from Material arrived
    received = Column(Boolean, nullable=True)        # None = not checked yet


# ---------------------------------------------------------------------
# PAID STATUS AND PAYSLIPS (29 Oct 2026) - office and labour payroll alike.
#
# A payment is what was actually paid to one person for one month (office) or cycle (labour), and how:
# regular, early full month, final settlement or a custom amount, by WPS / bank / cash / cheque. The figures
# behind it are copied onto it as they stood, so the payslip printed from it a year later says what was paid.
# A carry is what moved to the next month because the month changed after it was paid. A payslip is a version
# of the slip for a payment - a new one is a new row, never written over the last.
# ---------------------------------------------------------------------
class PayPayment(Base):
    __tablename__ = "pay_payments"
    id = Column(Integer, primary_key=True)
    kind = Column(String, nullable=False, index=True)          # office | labour
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    month_year = Column(String, nullable=False, index=True)    # "October 2026" - the month (office) or cycle (labour)
    source_id = Column(Integer, nullable=True, index=True)     # payroll_lines.id (office) / employee_summaries.id (labour)
    run_id = Column(Integer, nullable=True, index=True)        # payroll_runs.id (office)
    pay_type = Column(String, default="regular")               # regular | balance | early_full | final | custom
    amount = Column(Float, default=0.0)                        # paid now
    due = Column(Float, default=0.0)                           # what the month came to when this was paid
    paid_on = Column(Date, nullable=False)
    mode = Column(String, default="wps")                       # wps | bank | cash | cheque
    reference = Column(String, default="")
    note = Column(Text, default="")
    figures = Column(Text, default="")                         # JSON: the month's figures as they stood
    loan_repaid = Column(Float, default=0.0)                   # loan instalments taken with this payment
    void = Column(Boolean, default=False)
    void_reason = Column(String, default="")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PayCarry(Base):
    """A change to a month already paid in full, carried to the next month's additions & deductions."""
    __tablename__ = "pay_carries"
    id = Column(Integer, primary_key=True)
    kind = Column(String, nullable=False, index=True)          # office | labour
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    payment_id = Column(Integer, ForeignKey("pay_payments.id"), nullable=True, index=True)
    from_month = Column(String, default="")
    to_month = Column(String, default="")
    amount = Column(Float, default=0.0)                        # + owed to him, - owed by him
    target_id = Column(Integer, nullable=True)                 # pay_items.id (office) / salary_adjustments.id (labour)
    note = Column(String, default="")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Payslip(Base):
    __tablename__ = "payslips"
    id = Column(Integer, primary_key=True)
    kind = Column(String, nullable=False, index=True)          # office | labour
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    payment_id = Column(Integer, ForeignKey("pay_payments.id"), nullable=False, index=True)
    month_year = Column(String, default="", index=True)
    version = Column(Integer, default=1)
    slip_no = Column(String, default="")                       # PS-IC011-2026-10-v1
    slip_type = Column(String, default="payslip")              # payslip | settlement
    data = Column(Text, default="")                            # JSON: everything printed - so it never changes
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ----------------------------------------------------------------------
# PURCHASING - deliveries against LPOs, and LPO names <-> Rentals names
# (31 Oct 2026, from the purchaser's questionnaire). See purchasing.py.
# ----------------------------------------------------------------------
class LpoReceipt(Base):
    """What came against one line of an LPO - the LPO's own delivery record.

    kind:
      delivered  - material that arrived; movement_id is the stock 'in' it made (or, for one booked before this
                   record existed, the booking it was matched to)
      service    - a service line done (pump, transport ...): never stock, its cost is the site's
      rentals    - hired material booked in on Rentals (movement_id = that hire-in); nothing is booked twice
      not_needed - the rest of the line closed: it will not come (damaged and returned, no longer needed)
    The line is kept by id and by material, so an edited LPO (its lines are rewritten) finds it again."""
    __tablename__ = "lpo_receipts"
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, nullable=False, index=True)
    line_id = Column(Integer, nullable=True, index=True)
    item_id = Column(Integer, nullable=True)
    line_key = Column(String, default="")
    kind = Column(String, default="delivered", index=True)
    qty = Column(Float, default=0.0)
    dn_no = Column(String, default="")
    dn_date = Column(Date, nullable=True)
    location = Column(String, default="")          # "" = central store
    movement_id = Column(Integer, nullable=True, index=True)
    request_line_id = Column(Integer, nullable=True, index=True)
    notes = Column(String, default="")
    tag = Column(String, default="")              # e.g. "purchasing questionnaire 31/10/2026"
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class RentalMap(Base):
    """An LPO's material and the Rentals material it is booked in as ('Ledger 1.2m' on the LPO is 'Rental
    Ledger 1.2M' on Rentals). One LPO material can be two Rentals materials ('Spigot / Nut & Bolt' = 'Spigot
    Pin' + 'Spigot Pin Nut/Bolt'), and two LPO materials one Rentals material. Matched by the LPO material's id,
    or by its name made plain (case, spaces and units ignored)."""
    __tablename__ = "rental_maps"
    id = Column(Integer, primary_key=True)
    lpo_item_id = Column(Integer, nullable=True, index=True)
    lpo_key = Column(String, default="", index=True)
    lpo_name = Column(String, default="")
    rental_item_id = Column(Integer, nullable=False, index=True)
    source = Column(String, default="")           # auto | questionnaire | manual
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class DieselEntry(Base):
    """Store > Diesel: every lot of diesel received at a site and every fill
    into a machine, with the time - so what came in and what was used can be
    set side by side, site by site. Kept in litres; the unit it was typed in
    is kept beside it. Received straight into a machine counts as received
    and used at once."""
    __tablename__ = "diesel_entries"
    id = Column(Integer, primary_key=True)
    site = Column(String, default="", index=True)
    kind = Column(String, default="use", index=True)     # in | use
    on_date = Column(Date, nullable=False, index=True)
    on_time = Column(String, default="")                  # HH:MM
    litres = Column(Float, default=0.0)
    unit = Column(String, default="L")                    # as typed: L | IG | USG
    qty = Column(Float, default=0.0)                      # as typed, in that unit
    supplier = Column(String, default="")
    dn_no = Column(String, default="")
    machine = Column(String, default="")                  # use: the machine; in: set when filled straight into it
    note = Column(String, default="")
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class CashExpected(Base):
    """Accounts > Cash forecast: a payment that is coming but is not a cheque yet (insurance, a licence, a deposit)
    - or the cost of a renewal on the Expiry reminder. Once - or every month / 3 months / year. Made a cheque: it
    becomes a PDC and leaves the forecast (it is counted there). Paid: it leaves too."""
    __tablename__ = "cash_expected"
    id = Column(Integer, primary_key=True)
    what = Column(String, default="")
    kind = Column(String, default="")               # Insurance, Licence, Rent, Deposit, Other ...
    amount = Column(Float, default=0.0)
    on_date = Column(Date, nullable=False, index=True)
    sure = Column(String, default="sure")           # sure | likely | maybe
    repeat = Column(String, default="once")         # once | month | quarter | year
    until = Column(Date, nullable=True)             # a repeat stops after this date
    direction = Column(String, default="out")       # out | in (money expected in that is not a client bill)
    bank = Column(String, default="ADCB")
    note = Column(String, default="")
    expiry_id = Column(Integer, nullable=True, index=True)   # the renewal on the Expiry reminder it is the cost of
    status = Column(String, default="open", index=True)      # open | cheque | paid | dropped
    pdc_id = Column(Integer, nullable=True)
    created_by = Column(Integer, nullable=True)
    updated_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class CashMove(Base):
    """A line the forecast finds by itself (a PDC, a client bill, a subcontractor certificate, salaries) changed on
    the forecast only - its date, amount, wording, note - or left out; kept by its key ("pdc:7", "client:12")."""
    __tablename__ = "cash_moves"
    id = Column(Integer, primary_key=True)
    key = Column(String, unique=True, index=True)
    on_date = Column(Date, nullable=True)
    amount = Column(Float, nullable=True)            # changed here only - the PDC / bill itself is not touched
    what = Column(String, nullable=True)
    skip = Column(Boolean, default=False)
    note = Column(String, default="")
    updated_by = Column(Integer, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
