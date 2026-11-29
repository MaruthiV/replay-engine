#pragma once

#include "book.hpp"

#include <limits>

namespace replay {

using Clock = uint64_t;
constexpr Clock never = std::numeric_limits<Clock>::max();

struct Message {
    uint64_t ordinal{};
    std::array<uint8_t, 50> payload{};
    uint8_t length{};
    Bytes bytes() const { return {payload.data(), length}; }
};
Message message(uint64_t ordinal, Bytes bytes);

struct Limits {
    size_t messages{}, bytes{}, history{};
    Clock retry{}, deadline{};
    unsigned attempts{};
};

enum class Policy { clean, skip, stop, recover };
enum class Validity { valid, stale, unavailable };
struct Observation {
    Clock at;
    uint64_t expected, boundary, first, end;
    std::string_view kind, reason;
    size_t held, bytes;
    unsigned attempt;
};

struct ReceiverHooks {
    std::function<void(Clock, uint64_t, uint64_t, unsigned)> request;
    std::function<void(const Observation&)> log;
    std::function<void(Clock, std::optional<Clock>, uint16_t, bool)> publish;
    std::function<void(uint64_t, const Book&)> verify;
};

class Receiver {
    struct Slot {
        uint64_t sequence{};
        Message data;
    };
    std::string session;
    Policy policy;
    Limits limits;
    ReceiverHooks hooks;
    std::vector<Slot> pending, recent;
    size_t slot_limit;
    Clock expires{never}, retry_at{never};
    uint64_t requested_first{};
    unsigned attempts{};
    void record(Clock now, std::string_view kind, std::string_view reason = {},
                uint64_t first = 0, uint64_t end = 0) const;
    void fail(Clock now, std::string_view reason);
    void advance(Clock now, const Message& data);
    void accept(Clock now, uint64_t seq, const Message& data);
    void request(Clock now);
public:
    Book book;
    Validity validity{Validity::valid};
    std::string reason;
    uint64_t expected{1}, boundary{1}, last_applied{}, repairs{}, failures{}, invalid_updates{}, old_duplicates{};
    size_t peak_held{}, peak_bytes{};
    Receiver(std::string session, Policy policy, Limits limits, ReceiverHooks hooks);
    void receive(Clock now, std::string_view packet_session, uint64_t first,
                 std::span<const Message> data, bool control = false);
    void timer(Clock now);
    void retention_miss(Clock now, uint64_t first);
    Clock next_timer() const { return std::min(expires, retry_at); }
    size_t reserved_bytes() const { return pending.capacity() * sizeof(Slot); }
};

}
