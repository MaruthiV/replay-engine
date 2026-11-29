#include "book.hpp"
#include "simulation.hpp"
#include "bench.hpp"

#include <charconv>
#include <fstream>
#include <iostream>
#include <stdexcept>

using namespace replay;

uint64_t integer(std::string_view text) {
    uint64_t value{};
    auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (error != std::errc{} || end != text.data() + text.size()) throw std::runtime_error("invalid integer");
    return value;
}

static void extract(int argc, char** argv) {
    if (argc < 6) throw std::runtime_error("extract requires archive, trace, EOF mode and symbols");
    std::ofstream output(argv[3], std::ios::binary);
    output.exceptions(std::ios::badbit | std::ios::failbit);
    write_trace_header(output);
    std::set<std::string> symbols(argv + 5, argv + argc);
    auto audit = scan_archive(argv[2], symbols, std::string_view(argv[4]) == "allow-close", [&](auto ordinal, Bytes b) {
        write_record(output, ordinal, b);
    });
    write_record(output, 0, {});
    output.close();
    std::cout << "{\"records\":" << audit.total << ",\"retained\":" << audit.kept
              << ",\"binaryfile_terminator\":" << (audit.terminator ? "true" : "false")
              << ",\"application_close\":true,\"types\":{";
    bool first = true;
    for (size_t i = 0; i < audit.counts.size(); ++i) {
        if (!audit.counts[i]) continue;
        if (!first) std::cout << ',';
        first = false;
        std::cout << '"' << char(i) << "\":[" << audit.counts[i] << ',' << audit.selected[i] << ']';
    }
    std::cout << "},\"locates\":{";
    first = true;
    for (auto& [locate, name] : audit.symbols) {
        if (!first) std::cout << ',';
        first = false;
        std::cout << '"' << name << "\":" << locate;
    }
    std::cout << "}}\n";
}

static void checkpoints(int argc, char** argv) {
    if (argc != 5 && argc != 6) throw std::runtime_error("checkpoints requires trace, dense count, stride and optional start");
    auto count = integer(argv[3]), stride = integer(argv[4]);
    auto start = argc == 6 ? integer(argv[5]) : 1;
    if (!start) throw std::runtime_error("dense comparison starts at sequence one or later");
    Book book;
    uint64_t seq{}, last{};
    auto emit = [&] {
        book.state(std::cout, seq + 1);
        std::cout << '\n';
        last = seq;
    };
    read_trace(argv[2], [&](auto ordinal, Bytes raw) {
        book.apply(decode(ordinal, raw));
        ++seq;
        if ((seq >= start && seq - start < count) || (stride && seq % stride == 0)) emit();
    });
    if (last != seq) emit();
}

int main(int argc, char** argv) {
    try {
        std::string_view command = argc > 1 ? argv[1] : "";
        if (command == "extract") extract(argc, argv);
        else if (command == "bench") bench_command(argc, argv);
        else if (command == "checkpoints") checkpoints(argc, argv);
        else if (command == "packets" || command == "replay") simulation_command(argc, argv, command == "packets");
        else throw std::runtime_error("unknown replay-core command");
        return 0;
    } catch (const std::exception& ex) {
        std::cerr << "replay-core: " << ex.what() << '\n';
        return 1;
    }
}
