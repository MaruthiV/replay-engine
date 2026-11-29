#include "simulation.hpp"
#include "receiver.hpp"

#include <algorithm>
#include <fstream>
#include <iostream>
#include <queue>
#include <sstream>

namespace replay {

struct Config {
    std::string session, policy;
    Clock start{}, end{}, nominal_delay{}, heartbeat{}, response{};
    size_t packet_count{}, packet_bytes{}, retention{}, resend_limit{};
    unsigned controls{};
    Limits limits;
    std::map<uint16_t, std::string> symbols;
};

struct Edit {
    std::string kind;
    uint64_t first{}, offset{}, count{};
    Clock delay{};
};

static Config config(std::istream& in) {
    Config c;
    in >> c.session >> c.policy >> c.start >> c.end >> c.nominal_delay
       >> c.packet_count >> c.packet_bytes >> c.heartbeat >> c.response
       >> c.limits.retry >> c.limits.deadline >> c.limits.attempts
       >> c.limits.messages >> c.limits.bytes >> c.limits.history >> c.retention
       >> c.resend_limit >> c.controls;
    size_t n{};
    in >> n;
    while (n-- && in) {
        uint16_t locate{};
        std::string name;
        in >> locate >> name;
        c.symbols.emplace(locate, name);
    }
    if (!in || c.controls > 2 || c.symbols.empty() || !c.packet_count || c.packet_count > 65534 || c.packet_bytes < 72 ||
        !c.heartbeat || !c.resend_limit || c.resend_limit > 65534 || c.start >= c.end || c.end >= (1ULL << 52))
        throw std::runtime_error("invalid simulation config");
    return c;
}

struct Packet {
    Clock time;
    uint64_t first;
    size_t count;
};

struct Corpus {
    std::vector<Message> data;
    std::vector<Packet> packets;
    bool ended{};
};

static Corpus corpus(const std::filesystem::path& path, const Config& c) {
    Corpus data;
    Clock latest{};
    size_t encoded{};
    read_trace(path, [&](uint64_t ordinal, Bytes raw) {
        latest = std::max(latest, number(raw, 5, 6) + c.nominal_delay);
        if (latest >= c.end) return;
        auto bytes = raw.size() + 2;
        bool split = data.packets.empty() || data.packets.back().count >= c.packet_count ||
                     encoded + bytes > c.packet_bytes ||
                     (data.packets.back().time < c.start && latest >= c.start);
        if (split) {
            data.packets.push_back({latest, data.data.size() + 1, 0});
            encoded = 20;
        }
        encoded += bytes;
        data.packets.back().time = latest;
        ++data.packets.back().count;
        data.data.push_back(message(ordinal, raw));
        data.ended = raw[0] == 'S' && raw[11] == 'C';
    });
    return data;
}

struct Delivery {
    Clock time;
    int rank;
    uint64_t serial, first;
    size_t count;
    bool retention_miss{};
    bool operator>(const Delivery& rhs) const {
        return std::tie(time, rank, serial) > std::tie(rhs.time, rhs.rank, rhs.serial);
    }
};

static std::string_view validity_name(Validity state) {
    if (state == Validity::stale) return "stale";
    if (state == Validity::unavailable) return "unavailable";
    return "valid";
}

static void level(std::ostream& out, const std::optional<std::pair<uint32_t, uint64_t>>& side) {
    if (side) out << '[' << side->first << ',' << side->second << ']';
    else out << "null";
}

static Policy parse_policy(const std::string& name) {
    if (name == "clean") return Policy::clean;
    if (name == "skip") return Policy::skip;
    if (name == "stop") return Policy::stop;
    if (name == "recover") return Policy::recover;
    throw std::runtime_error("unknown policy");
}

static void simulate(const Corpus& corpus, const Config& c, const std::vector<Edit>& edits,
                     const std::filesystem::path& dir) {
    std::ofstream quotes(dir / "quotes.jsonl"), gaps(dir / "gaps.jsonl");
    quotes.exceptions(std::ios::badbit | std::ios::failbit);
    gaps.exceptions(std::ios::badbit | std::ios::failbit);
    std::priority_queue<Delivery, std::vector<Delivery>, std::greater<>> queue;
    uint64_t serial{}, released{}, publish_id{}, episode{}, verified{}, oracle_next = 1;
    Book oracle;
    std::map<uint16_t, Quote> prior;
    Receiver* active{};
    auto advance_oracle = [&](uint64_t next) {
        while (oracle_next < next) {
            const auto& m = corpus.data.at(oracle_next++ - 1);
            oracle.apply(decode(m.ordinal, m.bytes()));
        }
    };
    auto emit = [&](Clock now, std::optional<Clock> exchange, uint16_t target, bool force) {
        if (now < c.start) return;
        for (auto& [locate, name] : c.symbols) {
            if (target && target != locate) continue;
            auto q = active->book.quote(locate);
            if (active->repairs && active->validity == Validity::valid) {
                advance_oracle(active->expected);
                if (oracle.quote(locate) != q) throw std::runtime_error("post-repair quote differs from clean sequence");
            }
            if (!force && prior.contains(locate) && prior.at(locate) == q) continue;
            prior[locate] = q;
            quotes << "{\"session\":\"" << c.session << "\",\"policy\":\"" << c.policy
                   << "\",\"symbol\":\"" << name << "\",\"at\":" << now << ",\"exchange\":";
            if (exchange) quotes << *exchange; else quotes << "null";
            quotes << ",\"seq\":";
            if (active->last_applied) quotes << active->last_applied; else quotes << "null";
            quotes << ",\"publication\":" << ++publish_id << ",\"bid\":";
            level(quotes, q.bid);
            quotes << ",\"ask\":";
            level(quotes, q.ask);
            quotes << ",\"trading\":\"" << q.trading << "\",\"hours\":" << q.hours
                   << ",\"opened\":" << q.opened << ",\"halted\":" << q.halted
                   << ",\"circuit_breaker\":" << q.circuit_breaker << ",\"validity\":\""
                   << validity_name(active->validity) << "\",\"reason\":\"" << active->reason << "\"}\n";
        }
    };
    auto log = [&](const Observation& o) {
        if (o.kind == "detected") ++episode;
        gaps << "{\"at\":" << o.at << ",\"episode\":" << episode << ",\"kind\":\"" << o.kind
             << "\",\"reason\":\"" << o.reason << "\",\"expected\":" << o.expected
             << ",\"boundary\":" << o.boundary << ",\"first\":" << o.first << ",\"end\":" << o.end
             << ",\"attempt\":" << o.attempt << ",\"held\":" << o.held << ",\"bytes\":" << o.bytes << "}\n";
    };
    auto request = [&](Clock now, uint64_t first, uint64_t end, unsigned) {
        uint64_t available = released - std::min<uint64_t>(released, c.retention) + 1;
        bool miss = first < available;
        if (end <= first || end > released + 1) throw std::runtime_error("invalid resend request");
        size_t n = std::min<uint64_t>(end - first, c.resend_limit);
        queue.push({now + c.response, 1, serial++, first, n, miss});
    };
    auto verify = [&](uint64_t next, const Book& actual) {
        advance_oracle(next);
        std::ostringstream lhs, rhs;
        oracle.state(lhs, next);
        actual.state(rhs, next);
        if (lhs.str() != rhs.str()) throw std::runtime_error("same-sequence recovery mismatch");
        ++verified;
    };
    Receiver receiver(c.session, parse_policy(c.policy), c.limits, {request, log, emit, verify});
    active = &receiver;
    std::map<uint64_t, std::vector<Edit>> changes;
    for (auto& edit : edits) changes[edit.first].push_back(edit);
    std::span<const Message> messages(corpus.data);
    auto deliver = [&](uint64_t first, size_t n, Clock now, bool end_marker = false) {
        receiver.receive(now, c.session, first, end_marker ? 65535 : static_cast<uint16_t>(n),
                         messages.subspan(first - 1, n));
    };
    size_t index{};
    while (index < corpus.packets.size() && corpus.packets[index].time < c.start) {
        const auto& p = corpus.packets[index++];
        deliver(p.first, p.count, p.time);
        released += p.count;
    }
    emit(c.start, {}, 0, true);
    Clock heartbeat = c.controls ? c.start + c.heartbeat : never;
    Clock final_probe = c.controls == 2 ? c.end - 1 : never;
    bool ended = false;
    while (true) {
        Clock next_packet = index < corpus.packets.size() ? corpus.packets[index].time : never;
        Clock next_delivery = queue.empty() ? never : queue.top().time;
        Clock now = std::min({next_packet, next_delivery, receiver.next_timer(), heartbeat, final_probe});
        if (now >= c.end) break;
        while (index < corpus.packets.size() && corpus.packets[index].time == now) {
            const auto& p = corpus.packets[index++];
            released += p.count;
            bool drop = false;
            Clock delay{};
            auto it = changes.find(p.first);
            if (it != changes.end()) {
                for (auto& edit : it->second) {
                    if (edit.kind == "drop") drop = true;
                    else if (edit.kind == "delay") delay = edit.delay;
                    else if (edit.kind == "copy" && edit.offset <= p.count && edit.count &&
                             edit.count <= p.count - edit.offset)
                        queue.push({now + edit.delay, 0, serial++, p.first + edit.offset, size_t(edit.count)});
                    else throw std::runtime_error("invalid scheduled edit");
                }
                changes.erase(it);
            }
            if (!drop) queue.push({now + delay, 0, serial++, p.first, p.count});
        }
        while (!queue.empty() && queue.top().time == now && queue.top().rank == 0) {
            auto p = queue.top();
            queue.pop();
            deliver(p.first, p.count, now);
        }
        if (final_probe == now) {
            deliver(released + 1, 0, now);
            final_probe = never;
        }
        if (heartbeat == now) {
            deliver(released + 1, 0, now);
            heartbeat += c.heartbeat;
        }
        if (!ended && c.controls && corpus.ended && index == corpus.packets.size()) {
            deliver(released + 1, 0, now, true);
            ended = true;
        }
        while (!queue.empty() && queue.top().time == now) {
            auto p = queue.top();
            queue.pop();
            if (p.retention_miss) receiver.retention_miss(now, p.first);
            else deliver(p.first, p.count, now);
        }
        if (receiver.next_timer() == now) receiver.timer(now);
    }
    if (!changes.empty()) throw std::runtime_error("schedule refers to absent or out-of-window original");
    if (receiver.validity == Validity::valid && c.policy == "recover") verify(receiver.expected, receiver.book);
    std::ofstream state(dir / "state.json");
    state.exceptions(std::ios::badbit | std::ios::failbit);
    receiver.book.state(state, receiver.expected);
    state << '\n';
    state.close();
    quotes.close();
    gaps.close();
    std::cout << "{\"repairs\":" << receiver.repairs << ",\"failures\":" << receiver.failures
              << ",\"canonical_checks\":" << verified << ",\"peak_held\":" << receiver.peak_held
              << ",\"peak_holdback_bytes\":" << receiver.peak_bytes
              << ",\"reserved_holdback_bytes\":" << receiver.reserved_bytes()
              << ",\"invalid_updates\":" << receiver.invalid_updates << ",\"old_duplicates\":" << receiver.old_duplicates
              << ",\"expected\":" << receiver.expected << ",\"boundary\":" << receiver.boundary
              << ",\"final_validity\":\"" << validity_name(receiver.validity) << "\"}\n";
}

void simulation_command(int argc, char** argv, bool list_only) {
    if (argc != (list_only ? 4 : 5)) throw std::runtime_error("invalid simulator arguments");
    std::ifstream input(argv[3]);
    auto c = config(input);
    auto trace = corpus(argv[2], c);
    if (list_only) {
        for (auto& p : trace.packets) {
            if (p.time >= c.start) std::cout << p.first << '\t' << p.count << '\t' << p.time << '\n';
        }
        return;
    }
    std::vector<Edit> edits;
    Edit edit;
    while (input >> edit.kind) {
        if (!(input >> edit.first >> edit.offset >> edit.count >> edit.delay))
            throw std::runtime_error("incomplete scheduled edit");
        edits.push_back(edit);
    }
    simulate(trace, c, edits, argv[4]);
}

}
