#include "book.hpp"

#include <algorithm>
#include <limits>
#include <ostream>
#include <stdexcept>

namespace replay {

void Book::insert(uint64_t id, Order order) {
    if (orders.contains(id)) throw std::runtime_error("duplicate live order");
    if (!order.shares || (order.side != 'B' && order.side != 'S'))
        throw std::runtime_error("invalid new order");
    auto& stock = stocks.at(order.locate);
    auto& levels = order.side == 'B' ? stock.bids : stock.asks;
    auto& total = levels[order.price];
    if (total > std::numeric_limits<uint64_t>::max() - order.shares)
        throw std::runtime_error("level quantity overflow");
    total += order.shares;
    orders.emplace(id, order);
}

void Book::reduce(uint64_t id, uint32_t shares) {
    auto& order = orders.at(id);
    if (!shares || shares > order.shares) throw std::runtime_error("invalid order reduction");
    auto& stock = stocks.at(order.locate);
    auto& levels = order.side == 'B' ? stock.bids : stock.asks;
    auto& total = levels.at(order.price);
    total -= shares;
    if (!total) levels.erase(order.price);
    order.shares -= shares;
    if (!order.shares) orders.erase(id);
}

void Book::apply(const Event& e) {
    if (e.type == 'S') {
        if (e.action == 'Q') hours = true;
        if (e.action == 'M' || e.action == 'C') hours = false;
        return;
    }
    if (e.type == 'W') {
        for (auto& [_, stock] : stocks) stock.circuit_breaker = true;
        return;
    }
    if (e.type == 'V') return;
    if (e.type == 'R') {
        if (!stocks.try_emplace(e.locate).second) throw std::runtime_error("duplicate directory");
        return;
    }
    if (!stocks.contains(e.locate)) throw std::runtime_error("unknown stock");
    auto& stock = stocks.at(e.locate);
    switch (e.type) {
    case 'A': case 'F':
        insert(e.id, {e.locate, e.side, e.price, e.shares, e.attribution});
        break;
    case 'D': case 'U': case 'E': case 'C': case 'X': {
        auto it = orders.find(e.id);
        if (it == orders.end() || it->second.locate != e.locate)
            throw std::runtime_error("unknown order");
        auto old = it->second;
        if (e.type == 'U') {
            if (!e.shares || orders.contains(e.replacement)) throw std::runtime_error("invalid replacement");
            auto& levels = old.side == 'B' ? stock.bids : stock.asks;
            auto level = levels.find(e.price);
            uint64_t total = level == levels.end() ? 0 : level->second;
            if (old.price == e.price) total -= old.shares;
            if (total > std::numeric_limits<uint64_t>::max() - e.shares)
                throw std::runtime_error("replacement level overflow");
            reduce(e.id, old.shares);
            insert(e.replacement, {old.locate, old.side, e.price, e.shares, old.attribution});
        } else {
            reduce(e.id, e.type == 'D' ? old.shares : e.shares);
        }
        break;
    }
    case 'H':
        if (e.action != 'T' && e.action != 'H' && e.action != 'P' && e.action != 'Q')
            throw std::runtime_error("unknown trading state");
        if (hours && e.action == 'T' && (stock.trading == 'H' || stock.trading == 'P' || stock.trading == 'Q'))
            stock.opened = true;
        stock.trading = e.action;
        if (e.action == 'T') stock.circuit_breaker = false;
        break;
    case 'h':
        if (e.action != 'T' && e.action != 'H') throw std::runtime_error("unknown operational state");
        if (e.venue == 'Q') stock.halted = e.action == 'H';
        break;
    case 'Q':
        if (e.action == 'O') stock.opened = true;
        break;
    }
}

Quote Book::quote(uint16_t locate) const {
    Quote q{{}, {}, '?', hours, false, false, false};
    auto it = stocks.find(locate);
    if (it == stocks.end()) return q;
    auto& s = it->second;
    if (!s.bids.empty()) q.bid.emplace(*s.bids.rbegin());
    if (!s.asks.empty()) q.ask.emplace(*s.asks.begin());
    q.trading = s.trading;
    q.opened = s.opened;
    q.halted = s.halted;
    q.circuit_breaker = s.circuit_breaker;
    return q;
}

void Book::state(std::ostream& out, uint64_t next) const {
    out << "{\"next\":" << next << ",\"hours\":" << int(hours) << ",\"orders\":[";
    std::vector<uint64_t> ids;
    ids.reserve(orders.size());
    for (auto& [id, _] : orders) ids.push_back(id);
    std::sort(ids.begin(), ids.end(), [&](auto a, auto b) {
        return std::tie(orders.at(a).locate, a) < std::tie(orders.at(b).locate, b);
    });
    bool first = true;
    for (auto id : ids) {
        auto& o = orders.at(id);
        if (!first) out << ',';
        first = false;
        out << '[' << o.locate << ',' << id << ",\"" << o.side << "\"," << o.price
            << ',' << o.shares << ',' << o.attribution << ']';
    }
    out << "],\"stocks\":[";
    first = true;
    for (auto& [locate, stock] : stocks) {
        if (!first) out << ',';
        first = false;
        out << '[' << locate << ",\"" << stock.trading << "\"," << int(stock.opened)
            << ',' << int(stock.halted) << ',' << int(stock.circuit_breaker);
        for (auto levels : {&stock.bids, &stock.asks}) {
            out << ",[";
            bool first_level = true;
            for (auto [price, shares] : *levels) {
                if (!first_level) out << ',';
                first_level = false;
                out << '[' << price << ',' << shares << ']';
            }
            out << ']';
        }
        out << ']';
    }
    out << "]}";
}

}
