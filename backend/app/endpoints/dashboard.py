from fastapi import APIRouter, Depends, Query
from fastapi import HTTPException, status
from datetime import datetime, timedelta
from datetime import datetime, timedelta
from ..database import (
    query_one,
    query_all,
    query_scalar,
    get_latest_rolling_table,
    get_latest_time_id,
    get_rolling_table_for_time_id,
    safe_table_name,
)
from ..schemas import (
    KPIResponse,
    CategoryCountResponse,
    CategoryRevenueResponse,
    ComboCountResponse,
    ABCXYZMatrixCell,
    ABCXYZMatrixResponse,
    ABCXYZArticleItem,
    CategoryHierarchyItem,
)
from ..endpoints.auth import get_current_user
from typing import Any, Dict, List, Optional
import pandas as pd

router = APIRouter(
    prefix="/dashboard", tags=["Dashboard"], dependencies=[Depends(get_current_user)]
)

# HELPER FUNCTION

BASE_DATE = datetime(2021, 1, 1)


def time_id_to_yyyy_mm(time_id: int) -> str:
    """
    Convert numeric TimeID to 'YYYY-MM' string.
    TimeID 1 = January 2021, TimeID 60 = December 2025, etc.
    """
    year = BASE_DATE.year + ((BASE_DATE.month + time_id - 2) // 12)
    month = ((BASE_DATE.month + time_id - 2) % 12) + 1
    return f"{year}-{month:02d}"


def year_month_to_time_id(year: int, month: int) -> int:
    """
    Convert year/month to TimeID (months since January 2021).
    """
    return (year - BASE_DATE.year) * 12 + month


def get_month_string_from_time_id(time_id: int) -> str:
    """
    Convert TimeID to month string in 'Month YYYY' format.
    TimeID represents months since January 2021 (TimeID=1).
    """
    if not time_id or not isinstance(time_id, int):
        return "Unknown month"

    try:
        year = BASE_DATE.year + ((BASE_DATE.month + time_id - 2) // 12)
        month = ((BASE_DATE.month + time_id - 2) % 12) + 1
        month_date = datetime(year, month, 1)
        return month_date.strftime("%B %Y")
    except Exception:
        return "Unknown month"


@router.get("/available-months")
async def get_available_months():
    """
    Get last 12 available months for dashboard filters.
    Uses rolling_abc_xyz_summary tables when available; falls back to raw data.
    """
    table_sql = """
        SELECT tablename
        FROM pg_catalog.pg_tables
        WHERE schemaname = 'public'
          AND tablename ~ '^rolling_abc_xyz_summary_[0-9]{4}_[0-9]{2}$'
        ORDER BY tablename DESC
        LIMIT 12
    """
    rows = query_all(table_sql)

    months = []
    if rows:
        for row in rows:
            table_name = row["tablename"]
            parts = table_name.split("_")
            year = int(parts[-2])
            month = int(parts[-1])
            label = datetime(year, month, 1).strftime("%B %Y")
            months.append(
                {
                    "id": year_month_to_time_id(year, month),
                    "name": label,
                    "year_month": f"{year}-{month:02d}",
                }
            )
    else:
        raw_sql = """
            SELECT DISTINCT TO_CHAR(invoice_date, 'YYYY-MM') AS ym
            FROM public."spoorthi_dataset_without_spares"
            ORDER BY ym DESC
            LIMIT 12
        """
        raw_rows = query_all(raw_sql)
        for row in raw_rows:
            ym = row["ym"]
            year, month = map(int, ym.split("-"))
            label = datetime(year, month, 1).strftime("%B %Y")
            months.append(
                {
                    "id": year_month_to_time_id(year, month),
                    "name": label,
                    "year_month": ym,
                }
            )

    return {"months": months}


@router.get("/kpis")
async def get_dashboard_kpis(time_id: Optional[str] = None):
    """
    Get KPIs for a specific month or the LATEST month.
    """
    if time_id is None:
        # find the max month
        max_date_sql = """
            SELECT MAX(invoice_date) as max_date
            FROM public."spoorthi_dataset_without_spares"
        """
        row = query_one(max_date_sql)
        if not row or not row["max_date"]:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No data found for KPIs.",
            )
        max_date = row["max_date"]
        # Format as YYYY-MM
        time_id = f"{max_date.year}-{max_date.month:02d}"
    else:
        # If numeric time_id sent by frontend, convert to YYYY-MM
        if time_id.isdigit():
            time_id = time_id_to_yyyy_mm(int(time_id))

    start_date = f"{time_id}-01"

    # Needs to be end of month, but a simple prefix match on TO_CHAR works too
    sql = """
        SELECT 
            SUM(ass_value) AS total_revenue,
            SUM(inv_quantity) AS total_quantity
        FROM public."spoorthi_dataset_without_spares"
        WHERE TO_CHAR(invoice_date, 'YYYY-MM') = %s
    """
    kpi_data = query_one(sql, (time_id,))

    if not kpi_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No KPI data found for the specified month.",
        )

    y, m = map(int, time_id.split("-"))
    month_val = datetime(y, m, 1)

    return KPIResponse(
        total_revenue=float(kpi_data["total_revenue"] or 0),
        total_quantity=int(kpi_data["total_quantity"] or 0),
        month_name=month_val.strftime("%B %Y"),
        time_id=0,  # Deprecated
    )


@router.get("/abc-count", response_model=List[CategoryCountResponse])
def get_abc_count(time_id: Optional[int] = None):
    """
    Get article count by ABC category.

    Args:
        time_id: Optional TimeID. If not provided, uses latest month's rolling table.

    Matches: dashboard_server.R -> abc_count_chart renderPlot

    SQL Query:
        SELECT abc_category, COUNT(*) as count
        FROM public."rolling_abc_xyz_summary_YYYY_MM"
        GROUP BY abc_category
        ORDER BY abc_category

    Functions Used:
        - get_latest_rolling_table() - find latest rolling summary table
        - safe_table_name() - safely quote table name
        - query_all() - execute query and get all rows

    Returns:
        [
            {"category": "A", "count": 150},
            {"category": "B", "count": 200},
            {"category": "C", "count": 100}
        ]
    """
    if time_id is None:
        table_name = get_latest_rolling_table()
    else:
        table_name = get_rolling_table_for_time_id(time_id)

    if not table_name:
        raise HTTPException(
            status_code=404, detail="No rolling ABC/XYZ summary table found"
        )

    table = safe_table_name(table_name)

    sql = f"""
        SELECT 
            abc_category as category,
            COUNT(*) as count
        FROM {table}
        GROUP BY abc_category
        ORDER BY abc_category
    """

    rows = query_all(sql)

    return [
        CategoryCountResponse(category=row["category"], count=int(row["count"]))
        for row in rows
    ]


@router.get("/abc-revenue", response_model=List[CategoryRevenueResponse])
def get_abc_revenue(time_id: Optional[int] = None):
    """
    Get revenue by ABC category (in millions).

    Args:
        time_id: Optional TimeID. If not provided, uses latest month's rolling table.

    Matches: dashboard_server.R -> abc_revenue_chart renderPlot

    SQL Query:
        SELECT abc_category, SUM(total_revenue) / 1e6 as revenue
        FROM public."rolling_abc_xyz_summary_YYYY_MM"
        GROUP BY abc_category
        ORDER BY abc_category

    Functions Used:
        - get_latest_rolling_table()
        - safe_table_name()
        - query_all()

    Returns:
        [
            {"category": "A", "revenue": 123.45},
            {"category": "B", "revenue": 67.89},
            {"category": "C", "revenue": 23.10}
        ]
    """
    if time_id is None:
        table_name = get_latest_rolling_table()
    else:
        table_name = get_rolling_table_for_time_id(time_id)

    if not table_name:
        raise HTTPException(
            status_code=404, detail="No rolling ABC/XYZ summary table found"
        )

    table = safe_table_name(table_name)

    sql = f"""
        SELECT 
            abc_category as category,
            SUM(total_revenue) / 1000000.0 as revenue
        FROM {table}
        GROUP BY abc_category
        ORDER BY abc_category
    """

    rows = query_all(sql)

    return [
        CategoryRevenueResponse(
            category=row["category"], revenue=round(float(row["revenue"]), 2)
        )
        for row in rows
    ]


@router.get("/xyz-count", response_model=List[CategoryCountResponse])
def get_xyz_count(time_id: Optional[int] = None):
    """
    Get article count by XYZ category.

    Args:
        time_id: Optional TimeID. If not provided, uses latest month's rolling table.

    Matches: dashboard_server.R -> xyz_count_chart renderPlot

    SQL Query:
        SELECT xyz_category, COUNT(*) as count
        FROM public."rolling_abc_xyz_summary_YYYY_MM"
        GROUP BY xyz_category
        ORDER BY xyz_category

    Functions Used:
        - get_latest_rolling_table()
        - safe_table_name()
        - query_all()

    Returns:
        [
            {"category": "X", "count": 120},
            {"category": "Y", "count": 180},
            {"category": "Z", "count": 150}
        ]
    """
    if time_id is None:
        table_name = get_latest_rolling_table()
    else:
        table_name = get_rolling_table_for_time_id(time_id)

    if not table_name:
        raise HTTPException(
            status_code=404, detail="No rolling ABC/XYZ summary table found"
        )

    table = safe_table_name(table_name)

    sql = f"""
        SELECT 
            xyz_category as category,
            COUNT(*) as count
        FROM {table}
        GROUP BY xyz_category
        ORDER BY xyz_category
    """

    rows = query_all(sql)

    return [
        CategoryCountResponse(category=row["category"], count=int(row["count"]))
        for row in rows
    ]


@router.get("/xyz-revenue", response_model=List[CategoryRevenueResponse])
def get_xyz_revenue(time_id: Optional[int] = None):
    """
    Get revenue by XYZ category (in millions).

    Args:
        time_id: Optional TimeID. If not provided, uses latest month's rolling table.

    Matches: dashboard_server.R -> xyz_revenue_chart renderPlot

    SQL Query:
        SELECT xyz_category, SUM(total_revenue) / 1e6 as revenue
        FROM public."rolling_abc_xyz_summary_YYYY_MM"
        GROUP BY xyz_category
        ORDER BY xyz_category

    Functions Used:
        - get_latest_rolling_table()
        - safe_table_name()
        - query_all()

    Returns:
        [
            {"category": "X", "revenue": 89.50},
            {"category": "Y", "revenue": 72.30},
            {"category": "Z", "revenue": 52.65}
        ]
    """
    if time_id is None:
        table_name = get_latest_rolling_table()
    else:
        table_name = get_rolling_table_for_time_id(time_id)

    if not table_name:
        raise HTTPException(
            status_code=404, detail="No rolling ABC/XYZ summary table found"
        )

    table = safe_table_name(table_name)

    sql = f"""
        SELECT 
            xyz_category as category,
            SUM(total_revenue) / 1000000.0 as revenue
        FROM {table}
        GROUP BY xyz_category
        ORDER BY xyz_category
    """

    rows = query_all(sql)

    return [
        CategoryRevenueResponse(
            category=row["category"], revenue=round(float(row["revenue"]), 2)
        )
        for row in rows
    ]


@router.get("/abc-xyz-count", response_model=List[ComboCountResponse])
def get_abc_xyz_count():
    """
    Get article count by ABC-XYZ combination.

    Matches: dashboard_server.R -> abc_xyz_count_chart renderPlot

    SQL Query:
        SELECT
            abc_category,
            xyz_category,
            abc_category || xyz_category as abc_xyz,
            COUNT(*) as count
        FROM public."rolling_abc_xyz_summary_YYYY_MM"
        GROUP BY abc_category, xyz_category
        ORDER BY abc_category, xyz_category

    Functions Used:
        - get_latest_rolling_table()
        - safe_table_name()
        - query_all()

    Returns:
        [
            {"abc_category": "A", "xyz_category": "X", "abc_xyz": "AX", "count": 50},
            {"abc_category": "A", "xyz_category": "Y", "abc_xyz": "AY", "count": 60},
            {"abc_category": "A", "xyz_category": "Z", "abc_xyz": "AZ", "count": 40},
            {"abc_category": "B", "xyz_category": "X", "abc_xyz": "BX", "count": 70},
            ...
        ]
    """
    table_name = get_latest_rolling_table()

    if not table_name:
        raise HTTPException(
            status_code=404, detail="No rolling ABC/XYZ summary table found"
        )

    table = safe_table_name(table_name)

    sql = f"""
        SELECT 
            abc_category,
            xyz_category,
            abc_category || xyz_category as abc_xyz,
            COUNT(*) as count
        FROM {table}
        GROUP BY abc_category, xyz_category
        ORDER BY abc_category, xyz_category
    """

    rows = query_all(sql)

    return [
        ComboCountResponse(
            abc_category=row["abc_category"],
            xyz_category=row["xyz_category"],
            abc_xyz=row["abc_xyz"],
            count=int(row["count"]),
        )
        for row in rows
    ]


# ========== EXPORT ENDPOINTS ==========

from fastapi.responses import StreamingResponse
import io
import csv


@router.get("/export/rolling-abc-xyz")
async def export_rolling_abc_xyz():
    """
    Export the latest Rolling ABC/XYZ Analysis results as CSV.
    Downloads the full results from the latest monthly rolling ABC/XYZ summary table.
    """
    table_name = get_latest_rolling_table()
    if not table_name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No rolling ABC/XYZ summary table found.",
        )

    table = safe_table_name(table_name)

    # Matches R: dbReadTable(db_conn, latest_table) — all columns, no joins
    sql = f"SELECT * FROM {table} ORDER BY abc_category, xyz_category, total_revenue DESC"

    rows = query_all(sql)

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No data available for export.",
        )

    # Convert to pandas DataFrame and then to CSV
    df = pd.DataFrame(rows)
    output = io.StringIO()
    df.to_csv(output, index=False)
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=rolling_abc_xyz_analysis.csv"
        },
    )


FORECAST_HORIZONS = ("monthly", "bimonthly", "quarterly")

FORECAST_EXCEL_HEADERS = {
    "article_no": "Article No",
    "article_description": "Article Description",
    "product_category": "Product Category",
    "abc_category": "ABC Category",
    "monthly_period": "Monthly Period",
    "monthly_forecast": "Monthly Forecast",
    "bimonthly_period": "Bimonthly Period",
    "bimonthly_forecast": "Bimonthly Forecast",
    "quarterly_period": "Quarterly Period",
    "quarterly_forecast": "Quarterly Forecast",
    "forecast_generated_at": "Forecast Generated At",
}


@router.get("/export/forecast")
async def export_forecast(
    format: str = Query("csv", pattern="^(csv|xlsx)$"),
    horizon: Optional[str] = Query(None, pattern="^(monthly|bimonthly|quarterly)$"),
    history: bool = Query(False),
):
    """
    Export Demand Forecast results as CSV or XLSX.
    By default only the latest forecast run is exported: one row per article,
    all articles on the same monthly/bimonthly/quarterly window. `history=true`
    exports every past run instead (one row per article per month).
    Adds article_description and product_category (product master) and abc_category (latest rolling
    ABC/XYZ table) right after article_no. Optional `horizon` keeps only that
    horizon's period/forecast columns; omitted = all horizons.
    """
    # Confirm table exists
    table_check = query_one(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'public'
        AND table_name = 'final_sales_forecasts'
        LIMIT 1
    """
    )
    if not table_check:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No forecast table found."
        )

    # Item-wise ABC from the latest rolling ABC/XYZ run; articles not in it stay blank
    rolling_table = get_latest_rolling_table()
    if rolling_table:
        abc_join = (
            f'LEFT JOIN public."{rolling_table}" rl ON rl.article_no = f.article_no'
        )
        abc_col = "COALESCE(rl.abc_category, '') AS abc_category"
    else:
        abc_join = ""
        abc_col = "'' AS abc_category"

    # Each run forecasts one starting month; the latest run is the latest monthly_period
    latest_filter = (
        ""
        if history
        else """
        WHERE TO_DATE(f.monthly_period, 'MM/YYYY') = (
            SELECT MAX(TO_DATE(monthly_period, 'MM/YYYY'))
            FROM public.final_sales_forecasts
        )
        """
    )

    rows = query_all(
        f"""
        SELECT
            f.article_no,
            COALESCE(NULLIF(pm.description, ''), NULLIF(pm.article_name, ''), f.article_no) AS article_description,
            NULLIF(TRIM(pm.category), '') AS product_category,
            {abc_col},
            f.monthly_period,
            f.monthly_forecast,
            f.bimonthly_period,
            f.bimonthly_forecast,
            f.quarterly_period,
            f.quarterly_forecast,
            f.forecast_generated_at
        FROM public.final_sales_forecasts f
        LEFT JOIN public.sphoorti_product_master pm ON pm.article_no = f.article_no
        {abc_join}
        {latest_filter}
        ORDER BY f.article_no, TO_DATE(f.monthly_period, 'MM/YYYY')
        """
    )

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No forecast data available for export.",
        )

    df = pd.DataFrame(rows)
    if horizon:
        dropped = [
            f"{h}_{suffix}"
            for h in FORECAST_HORIZONS
            if h != horizon
            for suffix in ("period", "forecast")
        ]
        df = df.drop(columns=dropped)
    filename = f"demand_forecast_{horizon}" if horizon else "demand_forecast"
    if history:
        filename += "_history"

    if format == "xlsx":
        # openpyxl cannot write tz-aware datetimes
        ts = pd.to_datetime(df["forecast_generated_at"])
        if ts.dt.tz is not None:
            ts = ts.dt.tz_localize(None)
        df["forecast_generated_at"] = ts
        df = df.rename(columns=FORECAST_EXCEL_HEADERS)

        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name="Demand Forecast", index=False)
            ws = writer.sheets["Demand Forecast"]
            ws.freeze_panes = "A2"
            for col_cells in ws.columns:
                width = max(len(str(c.value or "")) for c in col_cells[:200])
                ws.column_dimensions[col_cells[0].column_letter].width = min(
                    max(width + 2, 12), 60
                )
        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}.xlsx"},
        )

    output = io.StringIO()
    df.to_csv(output, index=False)
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}.csv"},
    )


@router.get("/export/cross-sell")
async def export_cross_sell():
    """
    Export Cross-Sell Recommendations as CSV.
    Downloads Distributor Code, Products Bought Together, and Suggested Product from the latest cross-sell table.
    """
    # Matches R: find_latest_table("cross_sell_") \u2014 any table starting with cross_sell_
    table_query = """
        SELECT tablename
        FROM pg_catalog.pg_tables
        WHERE schemaname = 'public'
          AND tablename ~ '^cross_sell_'
        ORDER BY tablename DESC
        LIMIT 1
    """

    result = query_one(table_query)

    if not result or not result.get("tablename"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No cross-sell recommendations table found.",
        )

    table_name = result["tablename"]

    # Matches R: dbReadTable(db_conn, latest_table) — all columns, no renaming
    rows = query_all(f'SELECT * FROM public."{table_name}" ORDER BY "Customer"')

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No cross-sell data available for export.",
        )

    # Convert to pandas DataFrame and then to CSV
    df = pd.DataFrame(rows)
    output = io.StringIO()
    df.to_csv(output, index=False)
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=cross_sell_recommendations.csv"
        },
    )


def _find_latest_table(pattern: str):
    """Find the latest table matching a regex pattern (e.g. '^customer_abc_xyz_fy_')."""
    sql = """
        SELECT tablename
        FROM pg_catalog.pg_tables
        WHERE schemaname = 'public'
          AND tablename ~ %s
        ORDER BY tablename DESC
        LIMIT 1
    """
    row = query_one(sql, (pattern,))
    return row["tablename"] if row else None


@router.get("/export/customer-abc-xyz-fy")
async def export_customer_abc_xyz_fy():
    """Export the latest Customer ABC/XYZ FY results as CSV."""
    table_name = _find_latest_table(r"^customer_abc_xyz_fy_")
    if not table_name:
        raise HTTPException(
            status_code=404, detail="No Customer ABC/XYZ FY table found."
        )

    rows = query_all(f'SELECT * FROM public."{table_name}" ORDER BY total_revenue DESC')
    if not rows:
        raise HTTPException(status_code=404, detail="No data available for export.")

    df = pd.DataFrame(rows)
    output = io.StringIO()
    df.to_csv(output, index=False)
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={table_name}.csv"},
    )


@router.get("/export/rfm-monthly")
async def export_rfm_monthly():
    """Export the latest RFM Monthly Scores as CSV."""
    table_name = _find_latest_table(r"^rfm_results_prediction_")
    if not table_name:
        raise HTTPException(status_code=404, detail="No RFM Monthly table found.")

    rows = query_all(f'SELECT * FROM public."{table_name}"')
    if not rows:
        raise HTTPException(status_code=404, detail="No data available for export.")

    df = pd.DataFrame(rows)
    output = io.StringIO()
    df.to_csv(output, index=False)
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={table_name}.csv"},
    )


@router.get("/export/ticket-size")
async def export_ticket_size():
    """
    Export high-value Ticket Size bands (20L-50L, 50L-1CR, 1CR+) for the 3 most
    recent financial years, covering both Customers and Products. Returns an
    XLSX workbook with one sheet per financial year.
    """
    LAKH = 100000
    CRORE = 100 * LAKH
    HIGH_VALUE_BANDS = ["20L-50L", "50L-1CR", "1CR+"]

    fy_rows = query_all(
        """
        SELECT DISTINCT
            CASE
                WHEN EXTRACT(MONTH FROM invoice_date) >= 4
                    THEN EXTRACT(YEAR FROM invoice_date)::int
                ELSE (EXTRACT(YEAR FROM invoice_date)::int - 1)
            END AS start_year
        FROM public."spoorthi_dataset_without_spares"
        WHERE invoice_date IS NOT NULL
        ORDER BY start_year DESC
        LIMIT 3
        """
    )
    if not fy_rows:
        raise HTTPException(status_code=404, detail="No invoice data available.")

    def band_for(revenue: float) -> str:
        if revenue <= 5 * LAKH:
            return "0-5L"
        elif revenue <= 20 * LAKH:
            return "5L-20L"
        elif revenue <= 50 * LAKH:
            return "20L-50L"
        elif revenue <= 1 * CRORE:
            return "50L-1CR"
        return "1CR+"

    band_order = {b: i for i, b in enumerate(HIGH_VALUE_BANDS)}
    sheets: Dict[str, pd.DataFrame] = {}

    for fy_row in fy_rows:
        start_year = int(fy_row["start_year"])
        end_year = start_year + 1
        fy_label = f"FY{str(start_year)[-2:]}-{str(end_year)[-2:]}"
        start_date = f"{start_year}-04-01"
        end_date = f"{end_year}-03-31"

        export_rows: List[Dict[str, Any]] = []

        customer_rows = query_all(
            '''
            SELECT customer_name AS "Name", SUM(ass_value) AS "Total_Revenue"
            FROM public."spoorthi_dataset_without_spares"
            WHERE invoice_date BETWEEN %s AND %s
            GROUP BY customer_name
            ''',
            (start_date, end_date),
        )
        for row in customer_rows:
            revenue = float(row["Total_Revenue"] or 0)
            band = band_for(revenue)
            if band not in HIGH_VALUE_BANDS:
                continue
            export_rows.append({
                "Dimension": "Customer",
                "Name": row["Name"],
                "Ticket_Band": band,
                "Revenue": revenue,
            })

        product_rows = query_all(
            '''
            SELECT
              d.article_no AS "ArticleNo",
              COALESCE(NULLIF(pm.description, ''), NULLIF(pm.article_name, ''), d.article_no) AS "Name",
              SUM(d.ass_value) AS "Total_Revenue"
            FROM public."spoorthi_dataset_without_spares" d
            LEFT JOIN public.sphoorti_product_master pm
              ON pm.article_no = d.article_no
            WHERE d.invoice_date BETWEEN %s AND %s
            GROUP BY d.article_no, "Name"
            ''',
            (start_date, end_date),
        )
        for row in product_rows:
            revenue = float(row["Total_Revenue"] or 0)
            band = band_for(revenue)
            if band not in HIGH_VALUE_BANDS:
                continue
            export_rows.append({
                "Dimension": "Product",
                "Name": row["Name"],
                "Ticket_Band": band,
                "Revenue": revenue,
            })

        export_rows.sort(
            key=lambda r: (r["Dimension"], band_order[r["Ticket_Band"]], -r["Revenue"])
        )

        sheets[fy_label] = pd.DataFrame(
            export_rows, columns=["Dimension", "Name", "Ticket_Band", "Revenue"]
        )

    if all(df.empty for df in sheets.values()):
        raise HTTPException(status_code=404, detail="No high-value ticket size data available.")

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for fy_label, df in sheets.items():
            df.to_excel(writer, sheet_name=fy_label, index=False)
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": "attachment; filename=ticket_size_high_value_bands.xlsx"
        },
    )


@router.get("/abc-xyz-matrix", response_model=ABCXYZMatrixResponse)
async def get_abc_xyz_matrix(time_id: Optional[int] = None):
    """
    Get 3×3 ABC×XYZ matrix with counts and revenue for each combination.
    Returns a wrapper with cells + period_label (FY info).
    Automatically falls back to the latest available table when the requested
    month's rolling table doesn't exist (e.g., future months Feb/Mar).
    """
    # Get the appropriate rolling table based on time_id
    table_name = None
    if time_id is None:
        table_name = get_latest_rolling_table()
    else:
        table_name = get_rolling_table_for_time_id(time_id)
        # Fallback to latest if future month doesn't have a table yet
        if not table_name:
            table_name = get_latest_rolling_table()

    if not table_name:
        raise HTTPException(
            status_code=404,
            detail="No rolling ABC/XYZ summary table found for the specified month",
        )

    # Parse period_label from table name (e.g., rolling_abc_xyz_summary_2025_12)
    parts = table_name.replace("rolling_abc_xyz_summary_", "").split("_")
    if len(parts) == 2:
        year, month = int(parts[0]), int(parts[1])
        # Determine FY: if month >= April, FY is year–(year+1), else (year-1)–year
        if month >= 4:
            fy_start = year
            fy_end = year + 1
        else:
            fy_start = year - 1
            fy_end = year
        period_label = f"FY {fy_start}-{str(fy_end)[-2:]}"
    else:
        period_label = "N/A"

    table = safe_table_name(table_name)

    sql = f"""
        SELECT 
            abc_category,
            xyz_category,
            COUNT(*) as count,
            SUM(total_revenue) as revenue
        FROM {table}
        WHERE abc_category IS NOT NULL AND xyz_category IS NOT NULL
        GROUP BY abc_category, xyz_category
        ORDER BY abc_category, xyz_category
    """

    rows = query_all(sql)

    cells = (
        [
            ABCXYZMatrixCell(
                abc=row["abc_category"],
                xyz=row["xyz_category"],
                count=int(row["count"]),
                revenue=float(row["revenue"] or 0),
            )
            for row in rows
        ]
        if rows
        else []
    )

    return ABCXYZMatrixResponse(cells=cells, period_label=period_label)


@router.get("/abc-xyz-products", response_model=List[ABCXYZArticleItem])
async def get_abc_xyz_products(
    abc: Optional[str] = None, xyz: Optional[str] = None, time_id: Optional[int] = None
):
    """
    List articles (with description, product category and rolling revenue/quantity)
    for an ABC×XYZ matrix cell, or for a single ABC or XYZ category when the other
    is omitted (dashboard bar-chart click). Sorted by revenue, highest first.
    Fetches from the rolling_abc_xyz_summary table so it matches the chart counts.
    """
    # Get the appropriate rolling table based on time_id
    table_name = None
    if time_id is None:
        table_name = get_latest_rolling_table()
    else:
        table_name = get_rolling_table_for_time_id(time_id)
        # Fallback to latest if future month doesn't have a table yet
        if not table_name:
            table_name = get_latest_rolling_table()

    if not table_name:
        raise HTTPException(
            status_code=404,
            detail="No rolling ABC/XYZ summary table found for the specified month",
        )

    if not abc and not xyz:
        raise HTTPException(status_code=400, detail="Provide abc, xyz or both")

    table = safe_table_name(table_name)

    filters, params = [], []
    if abc:
        filters.append("r.abc_category = %s")
        params.append(abc.upper())
    if xyz:
        filters.append("r.xyz_category = %s")
        params.append(xyz.upper())

    sql = f"""
        SELECT
            r.article_no,
            COALESCE(NULLIF(pm.description, ''), NULLIF(pm.article_name, ''), r.article_no) AS product_name,
            NULLIF(TRIM(pm.category), '') AS product_category,
            r.abc_category,
            r.xyz_category,
            r.total_revenue,
            r.total_quantity
        FROM {table} r
        LEFT JOIN (
            SELECT DISTINCT ON (BTRIM(article_no, E' \\t\\r\\n'))
                BTRIM(article_no, E' \\t\\r\\n') AS article_no, description, article_name, category
            FROM public.sphoorti_product_master
            ORDER BY BTRIM(article_no, E' \\t\\r\\n')
        ) pm ON pm.article_no = BTRIM(r.article_no, E' \\t\\r\\n')
        WHERE {" AND ".join(filters)}
        ORDER BY r.total_revenue DESC NULLS LAST, r.article_no
    """

    rows = query_all(sql, tuple(params))

    return [
        ABCXYZArticleItem(
            article_no=str(row["article_no"]),
            article_name=row.get("product_name") or "-",
            product_category=row.get("product_category"),
            abc_category=row.get("abc_category"),
            xyz_category=row.get("xyz_category"),
            total_revenue=float(row.get("total_revenue") or 0),
            total_quantity=float(row.get("total_quantity") or 0),
        )
        for row in rows
    ]


@router.get("/category-hierarchy", response_model=Dict[str, Any])
async def get_category_hierarchy(
    time_id: Optional[str] = None, metric: str = "revenue"
):
    """
    Get hierarchical category data for dual-circle pie chart.
    """
    if time_id is None:
        # find the max month
        max_date_sql = """
            SELECT MAX(invoice_date) as max_date
            FROM public."spoorthi_dataset_without_spares"
        """
        row = query_one(max_date_sql)
        if not row or not row["max_date"]:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="No data found."
            )
        max_date = row["max_date"]
        time_id = f"{max_date.year}-{max_date.month:02d}"

    # Main category colors
    category_colors = {
        "Monofilaments": "#4caf50",  # Green
        "Trading": "#2196f3",  # Blue
        "MISC": "#ff9800",  # Orange
    }

    # Subcategory mapping with lighter/darker shades
    subcategory_info = {
        "MCF": {"parent": "Monofilaments", "opacity": 0.9},
        "WMF": {"parent": "Monofilaments", "opacity": 0.7},
        "INH": {"parent": "Monofilaments", "opacity": 0.5},
        "INB": {"parent": "Monofilaments", "opacity": 0.3},
        "Happa": {"parent": "Monofilaments", "opacity": 0.2},
        "MSN": {"parent": "Trading", "opacity": 0.9},
        "TSN": {"parent": "Trading", "opacity": 0.8},
        "PP Woven Sack": {"parent": "Trading", "opacity": 0.7},
        "WMT": {"parent": "Trading", "opacity": 0.6},
        "Bird Net": {"parent": "Trading", "opacity": 0.5},
        "Knitted Fabric": {"parent": "Trading", "opacity": 0.4},
        "Knotted Netting": {"parent": "Trading", "opacity": 0.3},
        "Mulch Film": {"parent": "Trading", "opacity": 0.2},
        "Others": {"parent": "Trading", "opacity": 0.15},
    }

    # Helper to convert hex to rgba
    def hex_to_rgba(hex_color: str, opacity: float) -> str:
        hex_color = hex_color.lstrip("#")
        r, g, b = (
            int(hex_color[0:2], 16),
            int(hex_color[2:4], 16),
            int(hex_color[4:6], 16),
        )
        return f"rgba({r}, {g}, {b}, {opacity})"

    # Determine the column to aggregate
    value_column = "ass_value" if metric.lower() == "revenue" else "inv_quantity"

    # Spoorthi DB has no product category master table.
    # Return a single "All Products" aggregation for the selected month.
    main_sql = f"""
        SELECT 
            'All Products' as category,
            SUM({value_column}) as value
        FROM public."spoorthi_dataset_without_spares"
        WHERE TO_CHAR(invoice_date, 'YYYY-MM') = '{time_id}'
    """

    main_rows = query_all(main_sql)

    # No subcategories available without product master
    sub_rows = []

    # Build main categories response
    main_categories = [
        CategoryHierarchyItem(
            id=row["category"] or "All Products",
            label=row["category"] or "All Products",
            value=float(row["value"] or 0),
            color="#4caf50",
        )
        for row in main_rows
    ]

    # No subcategories
    subcategories = []

    return {
        "main_categories": [item.dict() for item in main_categories],
        "subcategories": [item.dict() for item in subcategories],
    }
