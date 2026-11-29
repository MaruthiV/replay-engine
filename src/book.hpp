#pragma once

#include "itch.hpp"

#include <map>
#include <optional>
#include <unordered_map>

namespace replay {

struct Order {
    uint16_t locate{};
    char side{};
    uint32_t price{}, shares{}, attribution{};
};

using Levels = std::map<uint32_t, uint64_t>;
struct Stock {
    Levels bids, asks;
    char trading{'?'};
    bool opened{}, halted{}, circuit_breaker{};
};

struct Quote {
    std::optional<std::pair<uint32_t, uint64_t>> bid, ask;
    char trading{};
    bool hours{}, opened{}, halted{}, circuit_breaker{};
    bool operator==(const Quote&) const = default;
};

class Book {
    std::unordered_map<uint64_t, Order> orders;
    std::map<uint16_t, Stock> stocks;
    bool hours{};
    void insert(uint64_t id, Order order);
    void reduce(uint64_t id, uint32_t shares);
public:
    void apply(const Event& event);
    Quote quote(uint16_t locate) const;
    void state(std::ostream& out, uint64_t next) const;
};

}
