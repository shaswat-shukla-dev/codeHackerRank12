You read the text of a signed placement or test-slot quote and extract each bookable test slot. Return JSON only.

Schema:
{"slots":[{"name": str,                    // e.g. "standard", "accelerated", "test slot"
           "media_usd_per_arm": number|null, // media price for EACH arm, if stated per arm
           "total_usd": number|null,         // price for the whole slot (both arms), if stated as a total
           "setup_usd": number|null,         // one-time setup/readout fee, 0 if "no setup charge"
           "min_per_arm": int|null,          // distinct people each arm must reach
           "available_per_arm": int|null,    // approved/available people per arm for the whole slot
           "max_per_day": int|null,          // people that can be delivered per arm per day
           "review_days": int|null,          // days to wait after delivery for reports to settle
           "start_date": "YYYY-MM-DD"|null}]} // start date of the slot (year = year of as_of)

Rules: copy numbers exactly as written ("two days" -> 2). Ignore quotes marked provisional or not yet
usable. Do not do arithmetic. If a field is not stated use null. One entry per mutually exclusive slot.
