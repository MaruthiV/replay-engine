#include "receiver.hpp"

#include <algorithm>
#include <stdexcept>

namespace replay {

Message message(uint64_t ordinal, Bytes raw) {
    validate(raw);
    Message m{};
    if (raw.size() > m.payload.size()) throw std::runtime_error("oversized ITCH record");
    m.ordinal = ordinal;
    m.length = static_cast<uint8_t>(raw.size());
    std::copy(raw.begin(), raw.end(), m.payload.begin());
    return m;
}

static Clock after(Clock now, Clock delay) {
    if (now >= never - delay) throw std::runtime_error("virtual clock overflow");
    return now + delay;
}

Receiver::Receiver(std::string id, Policy p, Limits l, ReceiverHooks h)
    : session(std::move(id)), policy(p), limits(l), hooks(std::move(h)),
      slot_limit(std::min(l.messages, l.bytes / sizeof(Slot))) {
    if (session.size() != 10 || !limits.retry || !limits.deadline || !limits.attempts)
        throw std::runtime_error("invalid receiver configuration");
    pending.reserve(slot_limit);
    if (reserved_bytes() > limits.bytes) throw std::runtime_error("holdback reservation exceeds budget");
    recent.resize(limits.history);
}

void Receiver::record(Clock now, std::string_view kind, std::string_view why, uint64_t first, uint64_t end) const {
    hooks.log({now, expected, boundary, first, end, kind, why, pending.size(), pending.size() * sizeof(Slot), attempts});
}

void Receiver::fail(Clock now, std::string_view why) {
    validity = Validity::unavailable;
    reason = why;
    ++failures;
    record(now, "failure", why);
    pending.clear();
    expires = retry_at = never;
    hooks.publish(now, {}, 0, true);
}

void Receiver::advance(Clock now, const Message& data) {
    Event event = decode(data.ordinal, data.bytes());
    try {
        book.apply(event);
    } catch (const std::runtime_error& ex) {
        if (policy != Policy::skip)
            throw std::runtime_error("file ordinal " + std::to_string(data.ordinal) + ": " + ex.what());
        ++invalid_updates;
        record(now, "invalid_update", ex.what(), expected, expected + 1);
    }
    if (!recent.empty()) recent[expected % recent.size()] = {expected, data};
    last_applied = expected++;
    if (validity == Validity::valid) hooks.publish(now, event.time, event.locate, false);
}

static bool same_payload(const Message& lhs, const Message& rhs) {
    return lhs.length == rhs.length && std::equal(lhs.bytes().begin(), lhs.bytes().end(), rhs.bytes().begin());
}

void Receiver::accept(Clock now, uint64_t seq, const Message& data) {
    if (seq < expected) {
        if (recent.empty() || recent[seq % recent.size()].sequence != seq) {
            ++old_duplicates;
        } else if (!same_payload(recent[seq % recent.size()].data, data)) {
            fail(now, "conflicting_copy");
        }
        return;
    }
    auto slot = std::lower_bound(pending.begin(), pending.end(), seq,
        [](const Slot& entry, uint64_t key) { return entry.sequence < key; });
    if (slot != pending.end() && slot->sequence == seq) {
        if (!same_payload(slot->data, data)) fail(now, "conflicting_copy");
        return;
    }
    if (seq == expected) {
        advance(now, data);
        while (!pending.empty() && pending.front().sequence == expected) {
            advance(now, pending.front().data);
            pending.erase(pending.begin());
        }
        return;
    }
    if (pending.size() == slot_limit) {
        fail(now, pending.size() >= limits.messages ? "hold_message_limit" : "hold_byte_limit");
        return;
    }
    pending.insert(slot, {seq, data});
    peak_held = std::max(peak_held, pending.size());
    peak_bytes = peak_held * sizeof(Slot);
}

void Receiver::request(Clock now) {
    uint64_t end = pending.empty() ? boundary : pending.front().sequence;
    if (expected != requested_first) attempts = 0;
    requested_first = expected;
    if (attempts == limits.attempts) {
        fail(now, "retry_limit");
        return;
    }
    ++attempts;
    retry_at = after(now, limits.retry);
    record(now, "request", {}, expected, end);
    hooks.request(now, expected, end, attempts);
}

void Receiver::receive(Clock now, std::string_view packet_session, uint64_t first,
                       uint16_t count, std::span<const Message> data) {
    if (packet_session != session) {
        record(now, "foreign_session");
        return;
    }
    bool control = count == 0 || count == 65535;
    if (!first || (control ? !data.empty() : data.size() != count) || first > never - data.size())
        throw std::runtime_error("invalid packet envelope");
    for (const auto& m : data) {
        if (m.length > m.payload.size()) throw std::runtime_error("bad payload length");
        validate(m.bytes());
    }
    if (validity == Validity::unavailable) return;
    auto previous_boundary = boundary;
    boundary = std::max(boundary, first + data.size());
    if (validity == Validity::stale && first > previous_boundary)
        record(now, "additional_gap", {}, previous_boundary, first);
    if (first > expected) {
        if (policy == Policy::clean) throw std::runtime_error("gap in clean control");
        if (validity != Validity::stale) record(now, "detected", {}, expected, first);
        if (policy == Policy::stop) {
            fail(now, "stop_on_gap");
            return;
        }
        if (policy == Policy::skip) expected = first;
        else if (validity == Validity::valid) {
            validity = Validity::stale;
            reason = "gap";
            expires = after(now, limits.deadline);
            hooks.publish(now, {}, 0, true);
        }
    }
    for (const auto& m : data) {
        accept(now, first++, m);
        if (validity == Validity::unavailable) return;
    }
    if (validity != Validity::stale) return;
    if (expected == boundary) {
        hooks.verify(expected, book);
        validity = Validity::valid;
        reason.clear();
        expires = retry_at = never;
        ++repairs;
        record(now, "repaired");
        requested_first = 0;
        attempts = 0;
        hooks.publish(now, {}, 0, true);
    } else if (expected != requested_first) {
        request(now);
    }
}

void Receiver::timer(Clock now) {
    if (validity != Validity::stale) return;
    if (now >= expires) fail(now, "deadline");
    else if (now >= retry_at) request(now);
}

void Receiver::retention_miss(Clock now, uint64_t first) {
    if (validity == Validity::stale && first == expected) fail(now, "retention_miss");
}

}
