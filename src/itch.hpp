#pragma once

#include <array>
#include <cstdint>
#include <filesystem>
#include <functional>
#include <iosfwd>
#include <set>
#include <span>
#include <string>
#include <vector>

namespace replay {

using Bytes = std::span<const uint8_t>;

uint64_t number(Bytes bytes, size_t offset, size_t width);
std::string symbol_at(Bytes bytes, size_t offset);
void validate(Bytes bytes);

struct Record {
    uint64_t ordinal{};
    std::vector<uint8_t> payload;
};

struct Event {
    uint64_t ordinal{}, time{}, id{}, replacement{};
    uint32_t shares{}, price{}, attribution{};
    uint16_t locate{};
    char type{}, side{}, action{}, venue{};
};

Event decode(uint64_t ordinal, Bytes bytes);

using Visitor = std::function<void(uint64_t, Bytes)>;
void write_trace_header(std::ostream& output);
void write_record(std::ostream& output, uint64_t ordinal, Bytes bytes);
void read_trace(const std::filesystem::path& path, const Visitor& visit);

struct Audit {
    uint64_t total{}, kept{};
    std::array<uint64_t, 256> counts{}, selected{};
    std::vector<std::pair<uint16_t, std::string>> symbols;
    bool terminator{}, close{};
};

Audit scan_archive(const std::filesystem::path& path, const std::set<std::string>& symbols,
                   bool allow_missing_terminator, const Visitor& visit);

}
