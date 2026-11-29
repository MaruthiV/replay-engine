#include "itch.hpp"

#include <algorithm>
#include <cstring>
#include <fstream>
#include <limits>
#include <map>
#include <stdexcept>
#include <zlib.h>

namespace replay {

static constexpr auto lengths = [] {
    std::array<uint8_t, 256> out{};
    for (auto [type, length] : std::initializer_list<std::pair<char, int>>{
        {'S',12}, {'R',39}, {'H',25}, {'Y',20}, {'L',26}, {'V',35}, {'W',12},
        {'K',28}, {'J',35}, {'h',21}, {'A',36}, {'F',40}, {'E',31}, {'C',36},
        {'X',23}, {'D',19}, {'U',35}, {'P',44}, {'Q',40}, {'B',19}, {'I',50}, {'N',20}}) {
        out[type] = length;
    }
    return out;
}();

uint64_t number(Bytes bytes, size_t offset, size_t width) {
    if (width > 8 || offset > bytes.size() || width > bytes.size() - offset)
        throw std::runtime_error("field outside payload");
    uint64_t value = 0;
    for (uint8_t byte : bytes.subspan(offset, width)) value = (value << 8) | byte;
    return value;
}

std::string symbol_at(Bytes bytes, size_t offset) {
    auto field = bytes.subspan(offset, 8);
    std::string name(field.begin(), field.end());
    name.erase(name.find_last_not_of(' ') + 1);
    return name;
}

void validate(Bytes bytes) {
    if (bytes.empty() || lengths[bytes[0]] == 0) throw std::runtime_error("unknown ITCH type");
    if (bytes.size() != lengths[bytes[0]])
        throw std::runtime_error("bad ITCH length for " + std::string(1, char(bytes[0])));
}

Event decode(uint64_t ordinal, Bytes b) {
    validate(b);
    Event e{};
    e.ordinal = ordinal;
    e.type = char(b[0]);
    e.locate = number(b, 1, 2);
    e.time = number(b, 5, 6);
    switch (e.type) {
    case 'A': case 'F':
        e.id = number(b, 11, 8);
        e.side = b[19];
        e.shares = number(b, 20, 4);
        e.price = number(b, 32, 4);
        if (e.type == 'F') e.attribution = number(b, 36, 4);
        break;
    case 'E': case 'C': case 'X':
        e.id = number(b, 11, 8);
        e.shares = number(b, 19, 4);
        break;
    case 'D': e.id = number(b, 11, 8); break;
    case 'U':
        e.id = number(b, 11, 8);
        e.replacement = number(b, 19, 8);
        e.shares = number(b, 27, 4);
        e.price = number(b, 31, 4);
        break;
    case 'S': case 'W': e.action = b[11]; break;
    case 'H': e.action = b[19]; break;
    case 'Q': e.action = b[39]; break;
    case 'h': e.venue = b[19]; e.action = b[20]; break;
    }
    return e;
}

static constexpr char magic[] = "RPLY001\n";

static void write_number(std::ostream& out, uint64_t value, int width) {
    for (int i = width - 1; i >= 0; --i) out.put(char(value >> (8 * i)));
}

void write_trace_header(std::ostream& out) { out.write(magic, 8); }

void write_record(std::ostream& out, uint64_t ordinal, Bytes bytes) {
    write_number(out, ordinal, 8);
    write_number(out, bytes.size(), 2);
    out.write(reinterpret_cast<const char*>(bytes.data()), bytes.size());
    if (!out) throw std::runtime_error("trace write failed");
}

void read_trace(const std::filesystem::path& path, const Visitor& visit) {
    std::ifstream in(path, std::ios::binary);
    char signature[8];
    if (!in.read(signature, 8) || std::memcmp(signature, magic, 8))
        throw std::runtime_error("invalid trace header: " + path.string());
    std::array<uint8_t, 10> header{};
    std::array<uint8_t, 256> payload{};
    uint64_t previous{};
    while (in.read(reinterpret_cast<char*>(header.data()), header.size())) {
        auto ordinal = number(header, 0, 8);
        auto size = number(header, 8, 2);
        if (!ordinal && !size && in.peek() == EOF && !in.bad()) return;
        if (ordinal <= previous || !size || size > payload.size() ||
            !in.read(reinterpret_cast<char*>(payload.data()), size))
            throw std::runtime_error("invalid trace record after ordinal " + std::to_string(previous));
        Bytes b(payload.data(), size);
        try {
            validate(b);
            visit(ordinal, b);
        } catch (const std::exception& ex) {
            throw std::runtime_error("file ordinal " + std::to_string(ordinal) + ": " + ex.what());
        }
        previous = ordinal;
    }
    throw std::runtime_error("truncated trace after ordinal " + std::to_string(previous));
}

class Inflater {
    std::ifstream input;
    z_stream stream{};
    std::array<uint8_t, 65536> compressed{};
    std::array<uint8_t, 65536> decoded{};
    size_t position{}, available{};
    bool finished{};

    bool refill() {
        if (finished) return false;
        stream.next_out = decoded.data();
        stream.avail_out = decoded.size();
        while (stream.avail_out == decoded.size()) {
            if (!stream.avail_in) {
                input.read(reinterpret_cast<char*>(compressed.data()), compressed.size());
                stream.next_in = compressed.data();
                stream.avail_in = static_cast<uInt>(input.gcount());
                if (!stream.avail_in) throw std::runtime_error("incomplete gzip stream");
            }
            int result = inflate(&stream, Z_NO_FLUSH);
            if (result == Z_STREAM_END) {
                if (stream.avail_in || input.peek() != EOF || input.bad())
                    throw std::runtime_error("trailing bytes after gzip member");
                finished = true;
                break;
            }
            if (result != Z_OK) throw std::runtime_error("invalid gzip data or trailer");
        }
        position = 0;
        available = decoded.size() - stream.avail_out;
        return available != 0;
    }
public:
    explicit Inflater(const std::filesystem::path& path) : input(path, std::ios::binary) {
        if (!input || inflateInit2(&stream, 31) != Z_OK)
            throw std::runtime_error("cannot open gzip archive: " + path.string());
    }
    ~Inflater() { inflateEnd(&stream); }
    bool read(std::span<uint8_t> destination) {
        size_t copied = 0;
        while (copied < destination.size()) {
            if (position == available && !refill()) {
                if (copied) throw std::runtime_error("truncated BinaryFILE field");
                return false;
            }
            auto count = std::min(destination.size() - copied, available - position);
            std::memcpy(destination.data() + copied, decoded.data() + position, count);
            position += count;
            copied += count;
        }
        return true;
    }
};

Audit scan_archive(const std::filesystem::path& path, const std::set<std::string>& symbols,
                   bool allow_missing_terminator, const Visitor& visit) {
    Inflater input(path);
    std::array<uint8_t, 2> header{};
    std::array<uint8_t, 256> payload{};
    std::array<uint8_t, 65536> locates{};
    std::map<uint16_t, std::string> directory;
    std::set<std::string> found;
    Audit audit;
    try {
        while (input.read(header)) {
            auto size = number(header, 0, 2);
            if (!size) {
                audit.terminator = true;
                if (input.read(std::span(payload).first(1))) throw std::runtime_error("data after terminator");
                break;
            }
            if (size > payload.size() || !input.read(std::span(payload).first(size)))
                throw std::runtime_error("oversized or missing payload");
            Bytes b(payload.data(), size);
            validate(b);
            char type = char(b[0]);
            auto locate = number(b, 1, 2);
            if (!audit.total && (type != 'S' || b[11] != 'O'))
                throw std::runtime_error("missing start-of-messages");
            if (audit.close) throw std::runtime_error("application data after close");
            if (type == 'R') {
                if (!locate) throw std::runtime_error("zero directory locate");
                auto symbol = symbol_at(b, 11);
                auto [entry, fresh] = directory.emplace(locate, symbol);
                if (entry->second != symbol) throw std::runtime_error("locate reassigned within session");
                locates[locate] = symbols.contains(symbol) ? 2 : 1;
                if (fresh && locates[locate] == 2) {
                    if (!found.insert(symbol).second) throw std::runtime_error("ambiguous symbol");
                    audit.symbols.emplace_back(locate, symbol);
                }
            }
            bool global = type == 'S' || type == 'V' || type == 'W';
            bool named_ipo = type == 'K' && !locate;
            if ((global && locate) || (!global && !named_ipo && !locates[locate]))
                throw std::runtime_error("unresolved stock locate " + std::to_string(locate) + " on " + type);
            if (global || locates[locate] == 2 || (named_ipo && symbols.contains(symbol_at(b, 11)))) {
                visit(audit.total + 1, b);
                ++audit.selected[b[0]];
                ++audit.kept;
            }
            ++audit.counts[b[0]];
            ++audit.total;
            audit.close = type == 'S' && b[11] == 'C';
        }
        if (!audit.close) throw std::runtime_error("missing application close");
        if (!audit.terminator && !allow_missing_terminator) throw std::runtime_error("missing BinaryFILE terminator after close");
        if (found != symbols) throw std::runtime_error("selected symbol missing from directory");
    } catch (const std::exception& ex) {
        throw std::runtime_error(path.string() + " at file ordinal " + std::to_string(audit.total + 1) + ": " + ex.what());
    }
    return audit;
}

}
