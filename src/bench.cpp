#include "bench.hpp"
#include "book.hpp"

#include <algorithm>
#include <chrono>
#include <fstream>
#include <iostream>
#include <sys/resource.h>

namespace replay {

using Timer = std::chrono::steady_clock;

static uint64_t nanos(Timer::duration delta) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(delta).count();
}

void bench_command(int argc, char** argv) {
    if (argc < 7) throw std::runtime_error("bench requires mode, input, output directory, EOF rule and symbols");
    std::string mode = argv[2];
    std::filesystem::path input = argv[3], dir = argv[4];
    bool archive = mode == "file";
    bool latency = mode == "latency";
    if (!archive && !latency && mode != "predecoded") throw std::runtime_error("unknown benchmark mode");
    Book book;
    std::vector<Event> events;
    if (!archive) read_trace(input, [&](uint64_t ordinal, Bytes b) { events.push_back(decode(ordinal, b)); });
    std::vector<uint64_t> samples(latency ? events.size() : 0);
    uint64_t processed{}, source_records{}, timer_overhead{};
    if (latency) {
        std::array<uint64_t,1024> empty{};
        for (auto& sample : empty) {
            auto a = Timer::now();
            sample = nanos(Timer::now() - a);
        }
        std::sort(empty.begin(), empty.end());
        timer_overhead = empty[empty.size()/2];
    }
    auto before = Timer::now();
    if (archive) {
        auto audit = scan_archive(input, std::set<std::string>(argv + 6, argv + argc),
                                  std::string_view(argv[5]) == "allow-close", [&](uint64_t ordinal, Bytes b) {
            book.apply(decode(ordinal, b));
        });
        processed = audit.kept;
        source_records = audit.total;
    } else {
        for (const auto& event : events) {
            if (latency) {
                auto start = Timer::now();
                book.apply(event);
                samples[processed] = nanos(Timer::now() - start);
            } else {
                book.apply(event);
            }
            ++processed;
        }
    }
    uint64_t elapsed = nanos(Timer::now() - before);
    uint64_t p50{}, p99{};
    if (latency && !samples.empty()) {
        std::ofstream raw(dir / "latency-ns.txt");
        raw.exceptions(std::ios::badbit | std::ios::failbit);
        for (auto sample : samples) raw << sample << '\n';
        raw.close();
        std::sort(samples.begin(), samples.end());
        p50 = samples[(samples.size() - 1)/2];
        p99 = samples[(samples.size()*99+99)/100-1];
    }
    std::ofstream state(dir / "state.json");
    state.exceptions(std::ios::badbit | std::ios::failbit);
    book.state(state, processed + 1);
    state.close();
    rusage usage{};
    if (getrusage(RUSAGE_SELF, &usage)) throw std::runtime_error("could not read peak RSS");
#ifdef __APPLE__
    uint64_t rss = usage.ru_maxrss;
#else
    uint64_t rss = uint64_t(usage.ru_maxrss)*1024;
#endif
    std::cout << "{\"mode\":\"" << mode << "\",\"elapsed_ns\":" << elapsed
              << ",\"retained_events\":" << processed << ",\"file_records\":" << source_records
              << ",\"latency_samples\":" << samples.size() << ",\"p50_ns\":" << p50
              << ",\"p99_ns\":" << p99 << ",\"timer_overhead_ns\":" << timer_overhead
              << ",\"peak_rss_bytes\":" << rss << "}\n";
}

}
