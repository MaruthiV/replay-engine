#include "receiver.hpp"

#include <iostream>
#include <sstream>
#include <stdexcept>

using namespace replay;

static void require(bool condition, const char* test) {
    if (!condition) throw std::runtime_error(test);
}

struct Harness {
    std::vector<Message> messages;
    std::vector<std::pair<uint64_t,uint64_t>> requests;
    std::vector<std::string> statuses;
    int verified{};
    Receiver receiver;
    static constexpr std::string_view id = "SESSION001";

    explicit Harness(Limits limits = {20, 4096, 4, 10, 40, 3})
        : receiver(std::string(id), Policy::recover, limits, {
            [&](Clock, uint64_t first, uint64_t end, unsigned) { requests.emplace_back(first, end); },
            [](const Observation&) {},
            [&](Clock, std::optional<Clock>, uint16_t, bool force) {
                if (force) statuses.push_back(receiver.validity == Validity::valid ? "valid" : receiver.reason);
            },
            [&](uint64_t next, const Book& actual) {
                Book clean;
                for (size_t seq = 1; seq < next; ++seq) {
                    const auto& m = messages.at(seq - 1);
                    clean.apply(decode(m.ordinal, m.bytes()));
                }
                std::ostringstream left, right;
                clean.state(left,next);
                actual.state(right,next);
                require(left.str() == right.str(), "divergent repair");
                ++verified;
            }}) {
        for (unsigned i = 1; i < 16; ++i) {
            std::array<uint8_t,12> raw{};
            raw[0] = 'S';
            raw[10] = i;
            raw[11] = 'S';
            messages.push_back(message(i, raw));
        }
    }

    void data(Clock now, size_t first, size_t count) {
        receiver.receive(now, id, first, static_cast<uint16_t>(count), std::span(messages).subspan(first - 1, count));
    }

    void control(Clock now, size_t first) { receiver.receive(now, id, first, 0, {}); }
};

static void overlap_and_repair() {
    Harness h;
    h.data(0,1,1);
    h.data(3,4,2);
    h.data(4,8,1);
    for (int i = 0; i < 1000; ++i) h.data(5,4,2);
    require(h.receiver.peak_held == 3 && h.requests.size() == 1, "duplicate storm expanded state");
    h.data(7,1,2);
    require(h.receiver.expected == 3 && h.receiver.validity == Validity::stale, "partial repair published");
    h.data(8,3,3);
    require(h.receiver.expected == 6 && h.receiver.validity == Validity::stale, "second gap lost");
    h.data(9,6,3);
    require(h.receiver.expected == 9 && h.verified == 1, "overlapping repair failed");
    require(h.statuses == std::vector<std::string>{"gap","valid"}, "wrong transition history");
    h.receiver.receive(10,"FOREIGN001",40,0,{});
    require(h.receiver.boundary == 9, "foreign watermark affected session");
    h.receiver.receive(11, Harness::id, 10, 65535, {});
    h.data(51,9,1);
    h.receiver.timer(51);
    require(h.receiver.expected == 10 && h.verified == 2, "tail repair exactly at deadline");
}

static void explicit_failures() {
    Harness retry;
    retry.control(1,4);
    retry.receiver.timer(11);
    retry.receiver.timer(21);
    retry.receiver.timer(31);
    require(retry.receiver.reason == "retry_limit" && retry.requests.size() == 3, "retry bound");
    retry.data(35,1,3);
    require(retry.receiver.expected == 1, "terminal state resumed");

    Harness deadline({20,4096,4,50,40,3});
    deadline.control(1,4);
    deadline.data(30,6,1);
    deadline.receiver.timer(41);
    require(deadline.receiver.reason == "deadline", "second hole extended deadline");

    Harness bytes({3,1,4,10,40,3});
    bytes.data(2,3,1);
    require(bytes.receiver.reason == "hold_byte_limit" && bytes.receiver.peak_bytes == 0, "byte cap exceeded");
    Harness count({1,4096,4,10,40,3});
    count.data(2,3,2);
    require(count.receiver.reason == "hold_message_limit" && count.receiver.peak_held == 1, "message cap exceeded");

    Harness retention;
    retention.control(3,6);
    retention.receiver.retention_miss(4,1);
    require(retention.receiver.reason == "retention_miss", "missing retention failure");
}

static void bad_envelopes() {
    Harness h;
    for (uint16_t count : {0,2,65535}) {
        bool rejected = false;
        try {
            h.receiver.receive(1, Harness::id, 1, count, std::span(h.messages).first(1));
        } catch (const std::runtime_error&) {
            rejected = true;
        }
        require(rejected && h.receiver.expected == 1 && h.receiver.boundary == 1, "malformed count changed receiver");
    }
}

static void conflicting_copies() {
    for (size_t first : {1,3}) {
        Harness h;
        h.data(1,first,1);
        auto conflicting = h.messages[first-1];
        conflicting.payload[10] += 1;
        h.receiver.receive(2,Harness::id,first,1,std::span(&conflicting,1));
        require(h.receiver.reason == "conflicting_copy", "conflict inside verification horizon");
    }
    Harness old;
    old.data(0,1,7);
    old.data(1,1,1);
    require(old.receiver.old_duplicates == 1 && old.receiver.expected == 8, "old duplicate policy");
}

int main() {
    try {
        overlap_and_repair();
        explicit_failures();
        conflicting_copies();
        bad_envelopes();
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
