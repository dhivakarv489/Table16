import os
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, flash, Response # type: ignore
from pymongo import MongoClient, ASCENDING, DESCENDING # type: ignore # type: ignorepip 
from bson.objectid import ObjectId # type: ignore
from dotenv import load_dotenv # type: ignore # type: ignorevnn

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "dev-secret")

MONGO_URI = os.getenv("MONGO_URI", "mongodb+srv://dhivakar:dhivakar123@cluster0.m7qoysg.mongodb.net/")
client = MongoClient(MONGO_URI)
db = client["parking"]

slots = db.slots         # { _id, name, level, type, notes, is_active }
bookings = db.bookings   # { _id, slot_id, plate, start, end, created_at, status }

# --- Helpful: indexes for fast overlap checks & reporting ---
slots.create_index([("name", ASCENDING)], unique=True)
bookings.create_index([("slot_id", ASCENDING)])
bookings.create_index([("start", ASCENDING)])
bookings.create_index([("end", ASCENDING)])
bookings.create_index([("status", ASCENDING)])

def parse_dt(dt_str):
    # HTML datetime-local -> naive datetime
    # Expect format 'YYYY-MM-DDTHH:MM'
    return datetime.strptime(dt_str, "%Y-%m-%dT%H:%M")

def overlaps(slot_id, start, end, exclude_id=None):
    """
    Check if (start, end) overlaps any active booking for slot_id.
    Overlap condition: start < existing_end AND end > existing_start
    """
    query = {
        "slot_id": ObjectId(slot_id),
        "status": {"$in": ["booked", "active"]},
        "$expr": {
            "$and": [
                {"$lt": ["$start", end]},
                {"$gt": ["$end", start]}
            ]
        }
    }
    if exclude_id:
        query["_id"] = {"$ne": ObjectId(exclude_id)}
    return bookings.find_one(query) is not None

def now_active_bookings(at=None):
    at = at or datetime.utcnow()
    return list(bookings.find({
        "status": {"$in": ["booked", "active"]},
        "start": {"$lte": at},
        "end": {"$gt": at}
    }))

@app.route("/")
def index():
    # Quick snapshot: free vs occupied right now
    all_slots = list(slots.find({"is_active": True}).sort("name", ASCENDING))
    active = now_active_bookings()
    occupied_slot_ids = {b["slot_id"] for b in active}
    free_slots = [s for s in all_slots if s["_id"] not in occupied_slot_ids]
    return render_template("index.html",
                           total=len(all_slots),
                           occupied=len(occupied_slot_ids),
                           free=len(free_slots),
                           free_slots=free_slots[:10],  # show a few
                           active=active[:10])

@app.route("/slots", methods=["GET", "POST"])
def manage_slots():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        level = request.form.get("level", "").strip()
        stype = request.form.get("type", "").strip()  # e.g., Regular/EV/Handicap
        notes = request.form.get("notes", "").strip()
        if not name:
            flash("Slot name is required.", "error")
            return redirect(url_for("manage_slots"))
        try:
            slots.insert_one({
                "name": name,
                "level": level,
                "type": stype or "Regular",
                "notes": notes,
                "is_active": True
            })
            flash(f"Slot '{name}' created.", "success")
        except Exception as e:
            flash(f"Error creating slot: {e}", "error")
        return redirect(url_for("manage_slots"))

    all_slots = list(slots.find().sort([("is_active", DESCENDING), ("name", ASCENDING)]))
    return render_template("slots.html", slots=all_slots)

@app.route("/slots/<slot_id>/toggle", methods=["POST"])
def toggle_slot(slot_id):
    s = slots.find_one({"_id": ObjectId(slot_id)})
    if not s:
        flash("Slot not found.", "error")
    else:
        slots.update_one({"_id": s["_id"]}, {"$set": {"is_active": not s.get("is_active", True)}})
        flash(f"Slot '{s['name']}' set to {'active' if not s.get('is_active', True) else 'inactive'}.", "success")
    return redirect(url_for("manage_slots"))

@app.route("/book", methods=["GET", "POST"])
def book():
    if request.method == "POST":
        slot_id = request.form.get("slot_id")
        plate = request.form.get("plate", "").strip().upper()
        start_str = request.form.get("start")
        end_str = request.form.get("end")

        if not (slot_id and plate and start_str and end_str):
            flash("All fields are required.", "error")
            return redirect(url_for("book"))

        start = parse_dt(start_str)
        end = parse_dt(end_str)
        if end <= start:
            flash("End time must be after start time.", "error")
            return redirect(url_for("book"))

        s = slots.find_one({"_id": ObjectId(slot_id), "is_active": True})
        if not s:
            flash("Selected slot is inactive or missing.", "error")
            return redirect(url_for("book"))

        if overlaps(slot_id, start, end):
            flash("Time range overlaps an existing booking for this slot.", "error")
            return redirect(url_for("book"))

        bookings.insert_one({
            "slot_id": s["_id"],
            "slot_name": s["name"],
            "plate": plate,
            "start": start,
            "end": end,
            "status": "booked",  # booked | active | completed | cancelled
            "created_at": datetime.utcnow()
        })
        flash("Booking created.", "success")
        return redirect(url_for("list_bookings"))

    active_slots = list(slots.find({"is_active": True}).sort("name", ASCENDING))
    return render_template("book.html", slots=active_slots)

@app.route("/bookings")
def list_bookings():
    q = {}
    plate = request.args.get("plate", "").strip().upper()
    if plate:
        q["plate"] = plate
    items = list(bookings.find(q).sort("start", DESCENDING).limit(200))
    return render_template("bookings.html", bookings=items, plate=plate)

@app.route("/bookings/<bid>/cancel", methods=["POST"])
def cancel_booking(bid):
    b = bookings.find_one({"_id": ObjectId(bid)})
    if not b:
        flash("Booking not found.", "error")
    else:
        if b["status"] in ["completed", "cancelled"]:
            flash("This booking is already completed/cancelled.", "info")
        else:
            bookings.update_one({"_id": b["_id"]}, {"$set": {"status": "cancelled"}})
            flash("Booking cancelled.", "success")
    return redirect(url_for("list_bookings"))

@app.route("/availability")
def availability():
    """
    Search free slots for a requested time range.
    """
    start_str = request.args.get("start")
    end_str = request.args.get("end")
    if not (start_str and end_str):
        flash("Choose start and end time for availability search.", "error")
        return redirect(url_for("index"))

    start = parse_dt(start_str)
    end = parse_dt(end_str)
    if end <= start:
        flash("End time must be after start time.", "error")
        return redirect(url_for("index"))

    active_slots = list(slots.find({"is_active": True}))
    conflicted = set()
    # Find bookings that overlap this window
    cursor = bookings.find({
        "status": {"$in": ["booked", "active"]},
        "$expr": {
            "$and": [
                {"$lt": ["$start", end]},
                {"$gt": ["$end", start]}
            ]
        }
    }, {"slot_id": 1})
    for b in cursor:
        conflicted.add(b["slot_id"])
    free = [s for s in active_slots if s["_id"] not in conflicted]
    # Render on index page snapshot style
    return render_template("index.html",
                           total=len(active_slots),
                           occupied=len(conflicted),
                           free=len(free),
                           free_slots=free,
                           active=[],
                           start=start,
                           end=end)

@app.route("/reports", methods=["GET", "POST"])
def reports():
    """
    Simple utilization report: total hours booked per slot in a date range.
    """
    default_start = (datetime.utcnow() - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    default_end = datetime.utcnow()

    if request.method == "POST":
        start = parse_dt(request.form.get("start"))
        end = parse_dt(request.form.get("end"))
    else:
        start = default_start
        end = default_end

    data = []
    all_slots = list(slots.find().sort("name", ASCENDING))
    for s in all_slots:
        # Sum overlapping durations within [start, end]
        total_seconds = 0
        for b in bookings.find({
            "slot_id": s["_id"],
            "status": {"$in": ["booked", "active", "completed"]},
            "$expr": {
                "$and": [
                    {"$lt": ["$start", end]},
                    {"$gt": ["$end", start]}
                ]
            }
        }):
            # Clip to window
            st = max(b["start"], start)
            en = min(b["end"], end)
            total_seconds += (en - st).total_seconds()
        hours = round(total_seconds / 3600.0, 2)
        data.append({"slot": s["name"], "hours": hours})
    # Sort by most used
    data.sort(key=lambda x: x["hours"], reverse=True)

    grand_total_hours = sum(d["hours"] for d in data)
    return render_template("reports.html",
                           rows=data,
                           start=start,
                           end=end,
                           total_hours=grand_total_hours)

@app.route("/reports/export.csv")
def export_csv():
    start_str = request.args.get("start")
    end_str = request.args.get("end")
    if not (start_str and end_str):
        # fallback: last 7 days
        start = (datetime.utcnow() - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = datetime.utcnow()
    else:
        start = parse_dt(start_str)
        end = parse_dt(end_str)

    all_slots = list(slots.find().sort("name", ASCENDING))
    lines = ["slot,hours"]
    for s in all_slots:
        total_seconds = 0
        for b in bookings.find({
            "slot_id": s["_id"],
            "status": {"$in": ["booked", "active", "completed"]},
            "$expr": {
                "$and": [
                    {"$lt": ["$start", end]},
                    {"$gt": ["$end", start]}
                ]
            }
        }):
            st = max(b["start"], start)
            en = min(b["end"], end)
            total_seconds += (en - st).total_seconds()
        hours = round(total_seconds / 3600.0, 2)
        lines.append(f"{s['name']},{hours}")

    csv_data = "\n".join(lines)
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=utilization_{start:%Y%m%d}_{end:%Y%m%d}.csv"}
    )

# --- Simple status updater (optional hook or cron) ---
@app.route("/_tick")
def tick():
    """
    Transition bookings based on current time:
    - booked -> active when start <= now < end
    - active -> completed when now >= end
    Idempotent if polled.
    """
    now = datetime.utcnow()
    bookings.update_many(
        {"status": "booked", "start": {"$lte": now}, "end": {"$gt": now}},
        {"$set": {"status": "active"}}
    )
    bookings.update_many(
        {"status": "active", "end": {"$lte": now}},
        {"$set": {"status": "completed"}}
    )
    return {"ok": True, "now": now.isoformat()}

if __name__ == "__main__":
    app.run(debug=True)
