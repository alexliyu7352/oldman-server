#pragma once
#include <Python.h>
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

// A regular expression over ASCII text without a line feed, matched as
// Python's `re` matches it: made from what re's own parser reads
// (oldman_server.native.expressions). It backtracks, as `re` does, so the
// first way to match is the same one.
namespace probe::expression {
struct Set {  // of characters
    std::uint64_t bits[2] = {0, 0};
    bool operator==(const Set&) const = default;
    bool has(char c) const { return bits[static_cast<unsigned char>(c) >> 6] >> (c & 63) & 1; }
    void add(const Set& other) {
        bits[0] |= other.bits[0];
        bits[1] |= other.bits[1];
    }
};
constexpr Set every_character{{~std::uint64_t{0}, ~std::uint64_t{0}}};
struct Node {
    enum Kind {
        text,    // the `size` characters of the expression's text from `from`
        one,     // a character of `set`
        many,    // `min` to `max` of them, the most first
        few,     // the fewest first
        either,  // `body` and what follows it, or else `next`
        mark,    // where slot `min` is
        atomic,  // `body`: how it matches first is how it matches
        ahead,   // `body` follows, or does not (`negative`); it is not taken
        start,
        end,
        done,  // of a body, or all of it
    } kind;
    int next = -1;
    int body = -1;
    std::uint32_t min = 0, max = 0;
    std::uint32_t from = 0, size = 0;
    bool negative = false;
    bool rest = false;  // many, few: only the text's end follows
    Set set;
    // What a match from here on may begin with, and whether it may be at the
    // text's end: most choices are told by it, without a try.
    Set first;
    bool empty = false;
};
constexpr std::size_t most_values = 32;  // the groups asked for
struct Expression {
    std::vector<Node> nodes;
    std::string text;
    int entry = -1;
};
// unknown: too long a search (an expression may take a power of the text's
// length); Python's engine then has to tell.
enum class Answer : unsigned char { no, yes, unknown };

class Run {
    const Expression& expression;
    std::string_view text;
    std::uint32_t* slots;
    std::int64_t steps;
    int depth = 0;
    std::size_t stop = 0;

    bool may(const Node& node, std::size_t at) const { return at < text.size() ? node.first.has(text[at]) : node.empty; }
    bool rest(const Node& node, std::size_t at) {
        const auto left = text.size() - at;
        if (left < node.min || left > node.max) return false;
        if (node.set == every_character) return true;
        std::size_t count = 0;
        while (count < left && node.set.has(text[at + count])) ++count;
        steps -= static_cast<std::int64_t>(count / 8);
        return count == left;
    }
    Answer attempt(int index, std::size_t at) {
        if (depth == 200) return Answer::unknown;
        ++depth;
        const auto answer = from(index, at);
        --depth;
        return answer;
    }

public:
    Run(const Expression& expression, std::string_view text, std::uint32_t* slots)
        : expression(expression), text(text), slots(slots), steps(2000 + 16 * static_cast<std::int64_t>(text.size())) {}

    Answer from(int index, std::size_t at) {
        const auto* nodes = expression.nodes.data();
        for (;;) {
            const auto& node = nodes[index];
            if (--steps < 0) return Answer::unknown;
            switch (node.kind) {
            case Node::text:
                if (text.size() - at < node.size ||
                    std::memcmp(text.data() + at, expression.text.data() + node.from, node.size) != 0)
                    return Answer::no;
                at += node.size;
                break;
            case Node::one:
                if (at == text.size() || !node.set.has(text[at])) return Answer::no;
                ++at;
                break;
            case Node::many: {
                if (node.rest) {
                    if (!rest(node, at)) return Answer::no;
                    at = text.size();
                    break;
                }
                const auto most = std::min<std::size_t>(text.size() - at, node.max);
                std::size_t count = 0;
                while (count < most && node.set.has(text[at + count])) ++count;
                steps -= static_cast<std::int64_t>(count / 8);
                if (count < node.min) return Answer::no;
                for (const auto& next = nodes[node.next];; --count) {
                    if (may(next, at + count)) {
                        if (count == node.min) break;  // the last way: without a call
                        if (const auto answer = attempt(node.next, at + count); answer != Answer::no) return answer;
                    } else if (count == node.min) {
                        return Answer::no;
                    }
                    if (--steps < 0) return Answer::unknown;
                }
                at += count;
                break;
            }
            case Node::few: {
                if (node.rest) {
                    if (!rest(node, at)) return Answer::no;
                    at = text.size();
                    break;
                }
                std::size_t count = 0;
                for (; count < node.min; ++count)
                    if (at + count == text.size() || !node.set.has(text[at + count])) return Answer::no;
                for (const auto& next = nodes[node.next];; ++count) {
                    if (may(next, at + count))
                        if (const auto answer = attempt(node.next, at + count); answer != Answer::no) return answer;
                    if (count == node.max || at + count == text.size() || !node.set.has(text[at + count]))
                        return Answer::no;
                    if (--steps < 0) return Answer::unknown;
                }
            }
            case Node::either:
                if (may(nodes[node.body], at))
                    if (const auto answer = attempt(node.body, at); answer != Answer::no) return answer;
                break;
            case Node::mark: slots[node.min] = static_cast<std::uint32_t>(at); break;
            case Node::atomic:
            case Node::ahead: {
                const auto answer = attempt(node.body, at);
                if (answer == Answer::unknown) return answer;
                if ((answer == Answer::yes) == node.negative) return Answer::no;
                if (node.kind == Node::atomic) at = stop;
                break;
            }
            case Node::start:
                if (at) return Answer::no;
                break;
            case Node::end:
                if (at != text.size()) return Answer::no;
                break;
            case Node::done: stop = at; return Answer::yes;
            }
            index = node.next;
        }
    }
};
// `slots`: two for each group asked for, where it begins and ends.
inline Answer match(const Expression& expression, std::string_view text, std::uint32_t* slots) {
    return Run(expression, text, slots).from(expression.entry, 0);
}

// From the structure expressions.py makes; throws std::length_error for one
// that is too large when its repeats are written out.
class Builder {
    Expression& out;
    // What expressions.py calls the items: tuples that begin with one of these.
    enum Item { text, one, repeat, group, branch, atomic, ahead, start, end };

    static PyObject* field(PyObject* item, Py_ssize_t index) {
        auto* value = PyTuple_GetItem(item, index);
        if (!value) throw std::invalid_argument("not an item of an expression");
        return value;
    }
    static long number(PyObject* item, Py_ssize_t index) {
        const long value = PyLong_AsLong(field(item, index));
        if (value == -1 && PyErr_Occurred()) throw std::invalid_argument("not a number");
        return value;
    }
    static Set set(PyObject* item) {
        Set out;
        for (int half = 0; half < 2; ++half) {
            out.bits[half] = PyLong_AsUnsignedLongLong(field(item, 1 + half));
            if (PyErr_Occurred()) throw std::invalid_argument("not a set of characters");
        }
        return out;
    }
    int add(Node node) {
        if (out.nodes.size() == 500) throw std::length_error("a long expression");
        const auto take = [&node, this](int from) {
            node.first.add(out.nodes[from].first);
            node.empty |= out.nodes[from].empty;
        };
        switch (node.kind) {
        case Node::text:
            node.first.bits[static_cast<unsigned char>(out.text[node.from]) >> 6] |=
                std::uint64_t{1} << (out.text[node.from] & 63);
            break;
        case Node::one: node.first = node.set; break;
        case Node::many:
        case Node::few:
            node.first = node.set;
            if (!node.min) take(node.next);
            {
                auto after = node.next;
                while (out.nodes[after].kind == Node::mark) after = out.nodes[after].next;
                node.rest = out.nodes[after].kind == Node::end;
            }
            break;
        case Node::either:
            take(node.next);
            if (node.body >= 0) take(node.body);
            break;
        case Node::atomic: take(node.body); break;
        case Node::end: node.empty = true; break;
        case Node::done:
            node.first = every_character;
            node.empty = true;
            break;
        case Node::mark:
        case Node::ahead:
        case Node::start: take(node.next); break;
        }
        out.nodes.push_back(node);
        return static_cast<int>(out.nodes.size()) - 1;
    }
    int choice(int body, int next) {
        Node node{Node::either, next};
        node.body = body;
        return add(node);
    }
    int repeated(PyObject* item, int next) {
        const long min = number(item, 1), max = number(item, 2);  // -1: any number
        const bool most_first = number(item, 3) != 0;
        auto* body = field(item, 4);
        if (PyList_Size(body) == 1 && number(PyList_GetItem(body, 0), 0) == one) {
            Node node{most_first ? Node::many : Node::few, next};
            node.min = static_cast<std::uint32_t>(min);
            node.max = max < 0 ? ~std::uint32_t{0} : static_cast<std::uint32_t>(max);
            node.set = set(PyList_GetItem(body, 0));
            return add(node);
        }
        int at = next;
        if (max < 0) {
            // The body leads back to the choice. What it begins with is known
            // when it is there: until then it may be anything.
            at = add(Node{Node::either, next});
            out.nodes[at].first = every_character;
            out.nodes[at].empty = true;
            const int first = list(body, at);
            const int again = most_first ? first : next, other = most_first ? next : first;
            Node node{Node::either, other};
            node.body = again;
            node.first = out.nodes[next].first;
            node.first.add(out.nodes[first].first);
            node.empty = out.nodes[next].empty || out.nodes[first].empty;
            out.nodes[at] = node;
        } else {
            for (long i = min; i < max; ++i) {
                const int first = list(body, at);
                at = most_first ? choice(first, next) : choice(next, first);
            }
        }
        for (long i = 0; i < min; ++i) at = list(body, at);
        return at;
    }
    // The items from the last to the first, so that each knows what follows.
    int list(PyObject* items, int next) {
        for (auto i = PyList_Size(items); i-- > 0;) {
            auto* item = PyList_GetItem(items, i);
            switch (number(item, 0)) {
            case text: {
                Py_ssize_t size;
                const char* data = PyUnicode_AsUTF8AndSize(field(item, 1), &size);
                if (!data || !size) throw std::invalid_argument("not text");
                Node node{Node::text, next};
                node.from = static_cast<std::uint32_t>(out.text.size());
                node.size = static_cast<std::uint32_t>(size);
                out.text.append(data, static_cast<std::size_t>(size));
                next = add(node);
                break;
            }
            case one: {
                Node node{Node::one, next};
                node.set = set(item);
                next = add(node);
                break;
            }
            case repeat: next = repeated(item, next); break;
            case group: {
                const long value = number(item, 1);  // -1: not asked for
                if (value >= static_cast<long>(most_values)) throw std::length_error("too many groups");
                Node node{Node::mark, next};
                if (value >= 0) {
                    node.min = static_cast<std::uint32_t>(2 * value + 1);
                    next = add(node);
                }
                next = list(field(item, 2), next);
                if (value >= 0) {
                    node.min = static_cast<std::uint32_t>(2 * value);
                    node.next = next;
                    next = add(node);
                }
                break;
            }
            case branch: {
                auto* ways = field(item, 1);
                auto way = PyList_Size(ways) - 1;
                int at = list(PyList_GetItem(ways, way), next);
                while (way-- > 0) at = choice(list(PyList_GetItem(ways, way), next), at);
                next = at;
                break;
            }
            case atomic:
            case ahead: {
                const bool taken = number(item, 0) == atomic;
                const int stop = add(Node{Node::done});
                Node node{taken ? Node::atomic : Node::ahead, next};
                node.negative = !taken && number(item, 2) != 0;
                node.body = list(field(item, 1), stop);
                next = add(node);
                break;
            }
            case start: next = add(Node{Node::start, next}); break;
            case end: next = add(Node{Node::end, next}); break;
            default: throw std::invalid_argument("not an item of an expression");
            }
        }
        return next;
    }

public:
    Builder(Expression& out, PyObject* items) : out(out) {
        if (!PyList_Check(items)) throw std::invalid_argument("not an expression");
        out.entry = list(items, add(Node{Node::done}));
    }
};
}  // namespace probe::expression
