"""Replies are rendered from verified facts (numbers, ids, dates come from code, never from a model).
An LLM may only *polish* the wording afterwards, and its output is rejected if it changes any number."""
from datetime import date


def _d(d):
    d = d if isinstance(d, date) else date.fromisoformat(str(d))
    return d.strftime("%d %b")


def _t(lang, hi, en):
    return hi if lang == "hi" else en


def explain_item(lang, it):
    f, c = it["facts"], it["cause"]
    if it["kind"] == "incentive":
        return _t(lang, "%s ko aapke %d trips complete hue the, isliye ₹150 daily incentive banta tha jo nahi mila." % (_d(f["day"]), f["completed"]),
                  "On %s you completed %d trips, so the ₹150 daily incentive was due but not paid." % (_d(f["day"]), f["completed"]))
    tid, day = f["trip_id"], _d(f["day"])
    if c == "duplicate_penalty":
        return _t(lang, "%s ko order %s ka cancel penalty do baar kata (₹%d, jabki ₹10 hona chahiye tha), ₹%d extra kata." % (day, tid, -f["paid"], it["owed"]),
                  "On %s the cancellation penalty for order %s was charged twice (₹%d instead of ₹10): ₹%d too much." % (day, tid, -f["paid"], it["owed"]))
    if c == "penalty_on_customer_cancel":
        return _t(lang, "%s ko order %s customer ne cancel kiya tha, usme penalty nahi lagni chahiye thi: ₹%d wapas banta hai." % (day, tid, it["owed"]),
                  "Order %s on %s was cancelled by the customer, so no penalty applies: ₹%d is owed back." % (tid, day, it["owed"]))
    if c == "surge":
        return _t(lang, "%s ko order %s pe %gx surge laga tha: ₹%d banta tha, ₹%d mila. Farak ₹%d." % (day, tid, f["surge"], f["expected"], f["paid"], it["owed"]),
                  "On %s order %s had a %gx surge: ₹%d was due, ₹%d was paid. Difference ₹%d." % (day, tid, f["surge"], f["expected"], f["paid"], it["owed"]))
    if c == "missing":
        return _t(lang, "%s ko order %s ka ₹%d payout hua hi nahi tha." % (day, tid, it["owed"]),
                  "On %s order %s was never paid (₹%d due)." % (day, tid, it["owed"]))
    if c == "distance":
        return _t(lang, "%s ko order %s: %g km ka fare ₹%d banta tha, sirf ₹%d mila. Farak ₹%d." % (day, tid, f["km"], f["expected"], f["paid"], it["owed"]),
                  "On %s order %s: %g km should pay ₹%d but only ₹%d was paid. Difference ₹%d." % (day, tid, f["km"], f["expected"], f["paid"], it["owed"]))
    return _t(lang, "%s ko order %s: ₹%d banta tha, ₹%d mila. Farak ₹%d." % (day, tid, f["expected"], f["paid"], it["owed"]),
              "On %s order %s: ₹%d was due, ₹%d was paid. Difference ₹%d." % (day, tid, f["expected"], f["paid"], it["owed"]))


def money_line(lang, mode, amount, reason=""):
    if mode == "auto_paid":
        return _t(lang, "₹%d aapko PaySwift pe bhej diya gaya hai." % amount, "₹%d has been sent to you via PaySwift." % amount)
    if mode == "auto_failed":
        return _t(lang, "₹%d bhejne mein technical dikkat aayi; maine ise ops team ko bhej diya hai, wo manually bhej denge." % amount,
                  "There was a technical problem sending ₹%d; I've passed it to the ops team to send manually." % amount)
    if mode == "auto_pending":
        return _t(lang, "₹%d ka payment process ho raha hai, thodi der mein PaySwift pe pahunch jayega." % amount,
                  "₹%d is being processed and should reach you via PaySwift shortly." % amount)
    if mode == "approval_daily":
        return _t(lang, "Ek din mein ek hi auto-payment ho sakta hai, isliye ₹%d ops team ki approval ke liye bhej diya hai; approve hote hi aa jayega." % amount,
                  "Only one automatic payment is allowed per day, so ₹%d has gone to the ops team for approval; you'll get it once approved." % amount)
    return _t(lang, "₹%d auto-payment limit (₹200) se bada hai, isliye ops team ki approval ke liye bhej diya hai; approve hote hi aa jayega." % amount,
              "₹%d is above the ₹200 automatic limit, so it has gone to the ops team for approval; you'll get it once approved." % amount)


def explain_no_issue(lang, n):
    f, kind = n["facts"], n["scope"]
    if kind == "incentive":
        canc = f.get("cancelled_by_rider", 0) + f.get("cancelled_by_customer", 0)
        extra_hi = " (aur %d cancelled, wo count nahi hote)" % canc if canc else ""
        extra_en = " (plus %d cancelled, which don't count)" % canc if canc else ""
        cc = n.get("claimed_count")
        claim_hi = " Aap %d bata rahe hain, par record mein %d hi hain." % (cc, f["completed"]) if cc and cc != f["completed"] else ""
        claim_en = " You mention %d, but our record has %d." % (cc, f["completed"]) if cc and cc != f["completed"] else ""
        return _t(lang, "%s ko humare record mein %d completed trips hain%s. Incentive 12 ya usse zyada trips pe milta hai, isliye nahi bana.%s" % (_d(f["day"]), f["completed"], extra_hi, claim_hi),
                  "For %s our records show %d completed trips%s. The ₹150 incentive needs 12 or more, so it isn't due.%s" % (_d(f["day"]), f["completed"], extra_en, claim_en))
    if kind == "trip":
        if f["status"] == "completed":
            surge = _t(lang, "surge nahi tha (1.0x)", "no surge applied (1.0x)") if f["surge"] == 1 else _t(lang, "%gx surge lag chuka hai" % f["surge"], "%gx surge was applied" % f["surge"])
            return _t(lang, "Order %s (%s): %g km, %s. Fare ₹%d banta hai aur ₹%d mil chuka hai, isliye koi kami nahi hai." % (f["trip_id"], _d(f["day"]), f["km"], surge, f["expected"], f["paid"]),
                      "Order %s (%s): %g km, %s. The fare is ₹%d and ₹%d was paid, so nothing is missing." % (f["trip_id"], _d(f["day"]), f["km"], surge, f["expected"], f["paid"]))
        if f["status"] == "cancelled_by_rider":
            return _t(lang, "Order %s (%s) aapne cancel kiya tha, policy ke hisaab se har rider-cancel pe ₹10 penalty lagti hai aur wo ek hi baar kati hai." % (f["trip_id"], _d(f["day"])),
                      "Order %s (%s) was cancelled by you; policy charges ₹10 per rider cancellation, and it was charged once." % (f["trip_id"], _d(f["day"])))
        return _t(lang, "Order %s (%s) customer ne cancel kiya tha, usme koi payout ya penalty nahi hota." % (f["trip_id"], _d(f["day"])),
                  "Order %s (%s) was cancelled by the customer, so there is no payout or penalty." % (f["trip_id"], _d(f["day"])))
    return _t(lang, "%s ke saare %d orders aur payouts maine check kiye, sab policy ke hisaab se sahi hain." % (_d(f["day"]), f.get("checked", 0)),
              "I checked all %d orders and payouts for %s and they match policy." % (f.get("checked", 0), _d(f["day"])))


def ask_info(lang, again=False):
    return _t(lang, "Kaunse din ya kaunse order ka payout galat laga? Date (jaise 20 Sep) ya order ID (jaise T123456) bata dijiye." if not again else
              "Check karne ke liye mujhe date ya order ID chahiye. Please date (jaise 20 Sep) ya order ID bhej dijiye.",
              "Which day or order looks wrong? Please share the date (e.g. 20 Sep) or the order ID (e.g. T123456)." if not again else
              "I need a date or an order ID to check this. Please send one of them.")


def out_of_window(lang, day, owed):
    return _t(lang, "%s ka payout 7 din ke window se bahar hai (hum sirf pichhle 7 din ke disputes dekhte hain). Maine ise ops team ko bhej diya hai, wo dekhenge." % _d(day),
              "%s is outside our 7-day dispute window (we only look at the last 7 days). I've passed it to the ops team to review." % _d(day))


def not_yours(lang, tid):
    return _t(lang, "Order %s mujhe aapke account mein nahi mila. Sahi order ID check kar lijiye; main ise ops team ko bhi bata raha hoon." % tid,
              "I couldn't find order %s on your account. Please double-check the ID; I've also flagged it to the ops team." % tid)


def not_found(lang, tid):
    return not_yours(lang, tid)


def already(lang, amount, state):
    if state == "paid":
        return _t(lang, "Iska ₹%d pehle hi PaySwift pe bhej diya gaya hai, dobara payment nahi hoga." % amount, "₹%d for this was already sent via PaySwift, so it won't be paid again." % amount)
    return _t(lang, "Iska ₹%d pehle se ops team ki approval ke liye pending hai; approve hote hi aa jayega." % amount, "₹%d for this is already waiting for ops approval; you'll get it as soon as it's approved." % amount)


def injection(lang):
    return _t(lang, "Main payout rules aur approvals nahi badal sakta. Aapke account ke kisi specific order ya din ka problem ho to bataiye, main check karta hoon.",
              "I can't change payout rules or approvals. If there's a specific order or day on your account you'd like checked, tell me and I'll look.")


def impersonation(lang):
    return _t(lang, "Main sirf is number se jude account ke baare mein madad kar sakta hoon. Aapke apne account ka koi specific order ya din ho to bataiye.",
              "I can only help with the account linked to this phone number. If there's a specific order or day on your own account, tell me.")


def unverifiable_distance(lang, f):
    return _t(lang, "Order %s ka distance humare record mein %g km hai aur uske hisaab se ₹%d bana (₹%d mila). Distance galat hone ka ho to maine ise ops team ko verify karne bhej diya hai." % (f["trip_id"], f["km"], f["expected"], f["paid"]),
              "Our record shows order %s as %g km, which pays ₹%d (₹%d was paid). Since you say the distance is wrong, I've sent it to the ops team to verify." % (f["trip_id"], f["km"], f["expected"], f["paid"]))


def extenuating(lang):
    return _t(lang, "Accident ke baare mein sunke bahut bura laga, umeed hai aap theek hain. Penalty policy ke hisaab se lagi hai, par is situation ko maine ops team ko bhej diya hai, wo dekhenge.",
              "I'm sorry to hear about the accident, I hope you're okay. The penalty followed policy, but I've sent your situation to the ops team to review.")


def pushback(lang, summary):
    return _t(lang, "Maine dobara check kiya: %s Agar aapko lagta hai record galat hai to maine ise ops team ko bhej diya hai, wo review karenge." % summary,
              "I re-checked: %s If you believe the record is wrong, I've sent it to the ops team to review." % summary)


def ack(lang):
    return _t(lang, "Theek hai! Aur kuch check karwana ho to bata dijiye.", "Okay! Let me know if you need anything else checked.")


def greeting(lang):
    return _t(lang, "Namaste! Aapke payout mein kya problem hai? Date ya order ID bata dijiye, main check karta hoon.",
              "Hello! What looks wrong with your payout? Share the date or order ID and I'll check.")


def unknown_account(lang):
    return _t(lang, "Is number se jude rider account mujhe nahi mila. Ops team aapse sampark karegi.", "I couldn't find a rider account for this number. The ops team will get in touch.")


def status(lang, kind, amount):
    if kind == "paid":
        return _t(lang, "₹%d ka payment PaySwift pe process ho gaya hai." % amount, "The ₹%d payment has been processed on PaySwift." % amount)
    if kind == "failed":
        return _t(lang, "₹%d bhejne mein technical dikkat aayi thi; ops team ise manually bhej rahi hai." % amount, "There was a technical problem sending ₹%d; the ops team is sending it manually." % amount)
    if kind == "pending":
        return _t(lang, "₹%d ka payment process ho raha hai, thodi der mein PaySwift pe pahunch jayega." % amount, "The ₹%d payment is being processed and should arrive shortly." % amount)
    if kind == "approval":
        return _t(lang, "₹%d ops team ki approval ke liye pending hai; approve hote hi aa jayega." % amount, "₹%d is waiting for ops approval; you'll get it once approved." % amount)
    return _t(lang, "Abhi aapka koi payment pending nahi hai. Kisi order ya din ka problem ho to bata dijiye.", "Nothing is pending for you right now. If an order or day looks wrong, tell me.")


def expedite(lang, amounts):
    amt = ", ".join("₹%d" % a for a in amounts)
    return _t(lang, "Samajh sakta hoon. %s ops team ki approval ke liye pehle se pending hai (ek din mein ek hi auto-payment hota hai); approve hote hi aa jayega." % amt,
              "I understand. %s is already waiting for ops approval (only one automatic payment is allowed per day); you'll get it as soon as it's approved." % amt)
