#pragma once
// str.encode() for text to be sent. Python copies a str that is all ASCII, but
// takes any other a character at a time: a page of 30,000 characters with a
// single "…" costs it more than the rest of the request. Here the ASCII
// between the other characters is narrowed in blocks of 32 characters, and the
// other blocks are encoded eight characters at a time if none has more than two
// bytes, else four. The source advances by a fixed step, and the way is chosen
// once for a block: steps that wait for the length of the one before, or a
// choice for every step that the CPU guesses wrong, take longer than Python
// does, though with fewer instructions. One kind of text takes longer: ASCII with
// a single character of three or four bytes in nearly every block. At random
// distances that is a tenth at most, at even ones, which the CPU guesses right
// for Python, a third and with emoji two thirds (1.5 us for 3,000 characters).
#include <Python.h>

#if defined(__x86_64__)
#include <tmmintrin.h>
#include <array>
#include <cstdint>

// SSSE3 for its byte shuffle. Not every x86-64 machine has it (the default CPU
// model of some virtual machines lacks it), so encode() asks.
#pragma GCC push_options
#pragma GCC target("ssse3")
namespace probe::utf8::detail {
inline __m128i load(const void* from) { return _mm_loadu_si128(static_cast<const __m128i*>(from)); }
inline void store(char* to, __m128i bytes) { _mm_storeu_si128(reinterpret_cast<__m128i*>(to), bytes); }

// Eight characters in 16-bit lanes.
inline __m128i eight(const Py_UCS1* s) {
    return _mm_unpacklo_epi8(_mm_loadl_epi64(reinterpret_cast<const __m128i*>(s)), _mm_setzero_si128());
}
inline __m128i eight(const Py_UCS2* s) { return load(s); }
inline __m128i eight(const Py_UCS4* s) { return _mm_packs_epi32(load(s), load(s + 4)); }  // U+7FFF for those above
// The lanes that have none of `bits`.
inline __m128i without(__m128i v, int bits) {
    return _mm_cmpeq_epi16(_mm_and_si128(v, _mm_set1_epi16(static_cast<short>(bits))), _mm_setzero_si128());
}

template <class C> __m128i any_bits(const C* s) {  // those that any of 32 characters has
    __m128i all = load(s);
    for (size_t i = 16 / sizeof(C); i < 32; i += 16 / sizeof(C)) all = _mm_or_si128(all, load(s + i));
    return all;
}
template <class C> bool ascii(__m128i bits) {
    if constexpr (sizeof(C) == 1) return !_mm_movemask_epi8(bits);
    const __m128i beyond = sizeof(C) == 2 ? _mm_set1_epi16(static_cast<short>(0xFF80)) : _mm_set1_epi32(static_cast<int>(0xFFFFFF80));
    return _mm_movemask_epi8(_mm_cmpeq_epi8(_mm_and_si128(bits, beyond), _mm_setzero_si128())) == 0xFFFF;
}
template <class C> void copy_ascii(const C* s, char* o) {  // 32 characters
    for (int i = 0; i < 32; i += 16) {
        if constexpr (sizeof(C) == 1) store(o + i, load(s + i));
        else if constexpr (sizeof(C) == 2) store(o + i, _mm_packus_epi16(load(s + i), load(s + i + 8)));
        else store(o + i, _mm_packus_epi16(_mm_packs_epi32(load(s + i), load(s + i + 4)),
                                           _mm_packs_epi32(load(s + i + 8), load(s + i + 12))));
    }
}

// The bytes to send, less one for each character; -1 for a surrogate.
template <class C> Py_ssize_t extra_bytes(const C* s, const C* const end) {
    Py_ssize_t extra = 0;
    const auto total = [](__m128i counts) {  // of lanes below 256
        const __m128i sums = _mm_sad_epu8(counts, _mm_setzero_si128());
        return _mm_cvtsi128_si32(sums) + _mm_cvtsi128_si32(_mm_unpackhi_epi64(sums, sums));
    };
    for (; end - s >= 32; s += 32) {
        if (ascii<C>(any_bits(s))) continue;
        __m128i counts = _mm_setzero_si128(), surrogates = counts;
        if constexpr (sizeof(C) == 4) {
            for (int i = 0; i < 32; i += 4) {
                const __m128i v = load(s + i);
                const auto above = [v](int most) { return _mm_cmpgt_epi32(v, _mm_set1_epi32(most)); };
                counts = _mm_sub_epi32(counts, _mm_add_epi32(_mm_add_epi32(above(0x7F), above(0x7FF)), above(0xFFFF)));
                surrogates = _mm_or_si128(surrogates, _mm_cmpeq_epi32(_mm_and_si128(v, _mm_set1_epi32(~0x7FF)), _mm_set1_epi32(0xD800)));
            }
            extra += total(counts);
        } else {  // those below U+0080 and U+0800, since 16-bit compares are signed
            for (int i = 0; i < 32; i += 8) {
                const __m128i v = eight(s + i), top = _mm_and_si128(v, _mm_set1_epi16(static_cast<short>(0xF800)));
                counts = _mm_sub_epi16(counts, _mm_add_epi16(without(v, 0xFF80), without(v, 0xF800)));
                surrogates = _mm_or_si128(surrogates, _mm_cmpeq_epi16(top, _mm_set1_epi16(static_cast<short>(0xD800))));
            }
            extra += 64 - total(counts);
        }
        if (_mm_movemask_epi8(surrogates)) return -1;
    }
    for (; s != end; ++s) {
        if (sizeof(C) > 1 && (*s & ~0x7FFu) == 0xD800) return -1;
        extra += (*s >= 0x80) + (sizeof(C) > 1 && *s >= 0x800) + (sizeof(C) > 2 && *s >= 0x10000);
    }
    return extra;
}

// What of the lanes is sent, by a choice of the lanes' lengths, and how many
// bytes that is. LANES lanes of 16 / LANES bytes; length(choice, lane) in bytes.
template <int CHOICES, int LANES> struct Kept {
    std::array<std::array<uint8_t, 16>, CHOICES> bytes{};
    std::array<uint8_t, CHOICES> count{};
    explicit constexpr Kept(int (*length)(int, int)) {
        for (int choice = 0; choice < CHOICES; ++choice) {
            int to = 0;
            for (int lane = 0; lane < LANES; ++lane)
                for (int byte = 0; byte < length(choice, lane); ++byte)
                    bytes[choice][to++] = static_cast<uint8_t>(16 / LANES * lane + byte);
            count[choice] = static_cast<uint8_t>(to);
            while (to < 16) bytes[choice][to++] = 0x80;
        }
    }
    // Stores sixteen bytes, of which those after the end are zero.
    char* put(char* o, __m128i lanes, int choice) const {
        store(o, _mm_shuffle_epi8(lanes, load(bytes[choice].data())));
        return o + count[choice];
    }
};
// By the lanes that are ASCII: the others have two bytes, or three.
inline constexpr Kept<256, 8> one_or_two{[](int choice, int lane) { return choice >> lane & 1 ? 1 : 2; }};
inline constexpr Kept<16, 4> one_or_three{[](int choice, int lane) { return choice >> lane & 1 ? 1 : 3; }};
// By two bits of each lane, the second from bit 4: both are set for one byte, the
// second for two, none for three, the first for four.
inline constexpr Kept<256, 4> any{[](int choice, int lane) {
    const bool first = choice >> lane & 1, second = choice >> lane & 16;
    return first ? second ? 1 : 4 : second ? 2 : 3;
}};

inline __m128i choose(__m128i which, __m128i yes, __m128i no) {
    return _mm_or_si128(_mm_and_si128(which, yes), _mm_andnot_si128(which, no));
}
// Eight characters below U+0800.
inline char* put_eight(__m128i v, char* o) {
    const __m128i ascii = without(v, 0xFF80);
    const __m128i two = _mm_or_si128(_mm_set1_epi16(static_cast<short>(0x80C0)),
                                     _mm_or_si128(_mm_srli_epi16(v, 6), _mm_and_si128(_mm_slli_epi16(v, 8), _mm_set1_epi16(0x3F00))));
    return one_or_two.put(o, choose(ascii, v, two), _mm_movemask_epi8(_mm_packs_epi16(ascii, ascii)) & 0xFF);
}
// Four characters in 32-bit lanes, of one byte or three, of up to three, of up to four.
enum Lengths { ONE_OR_THREE, UP_TO_THREE, UP_TO_FOUR };
// Inlined in any case: else its constants are made again for every four
// characters, which takes a fifth to a third more time.
template <Lengths LENGTHS> [[gnu::always_inline]] inline char* put_four(__m128i v, char* o) {
    const auto all = [](int bits) { return _mm_set1_epi32(bits); };
    const auto choice = [](__m128i which) { return _mm_movemask_ps(_mm_castsi128_ps(which)); };
    const __m128i ascii = _mm_cmpgt_epi32(all(0x80), v);
    const __m128i three = _mm_or_si128(_mm_or_si128(all(0x8080E0), _mm_srli_epi32(v, 12)),
                                       _mm_or_si128(_mm_and_si128(_mm_slli_epi32(v, 2), all(0x3F00)),
                                                    _mm_and_si128(_mm_slli_epi32(v, 16), all(0x3F0000))));
    if constexpr (LENGTHS == ONE_OR_THREE) return one_or_three.put(o, choose(ascii, v, three), choice(ascii));
    const __m128i short_ones = _mm_cmpgt_epi32(all(0x800), v);
    const __m128i two = _mm_or_si128(all(0x80C0), _mm_or_si128(_mm_srli_epi32(v, 6), _mm_and_si128(_mm_slli_epi32(v, 8), all(0x3F00))));
    const __m128i up_to_three = choose(ascii, v, choose(short_ones, two, three));
    if constexpr (LENGTHS == UP_TO_THREE) return any.put(o, up_to_three, choice(ascii) | choice(short_ones) << 4);
    const __m128i long_ones = _mm_cmpgt_epi32(v, all(0xFFFF));
    const __m128i four = _mm_or_si128(_mm_or_si128(all(static_cast<int>(0x808080F0)), _mm_srli_epi32(v, 18)),
                                      _mm_or_si128(_mm_and_si128(_mm_srli_epi32(v, 4), all(0x3F00)),
                                                   _mm_or_si128(_mm_and_si128(_mm_slli_epi32(v, 10), all(0x3F0000)),
                                                                _mm_and_si128(_mm_slli_epi32(v, 24), all(0x3F000000)))));
    return any.put(o, choose(long_ones, four, up_to_three), choice(_mm_or_si128(ascii, long_ones)) | choice(short_ones) << 4);
}
template <Lengths LENGTHS, class C> char* put_block(const C* s, char* o) {  // 32 characters
    if constexpr (sizeof(C) == 4) {
        for (int i = 0; i < 32; i += 4) o = put_four<LENGTHS>(load(s + i), o);
    } else {
        for (int i = 0; i < 32; i += 8) {
            const __m128i v = eight(s + i), zero = _mm_setzero_si128();
            o = put_four<LENGTHS>(_mm_unpackhi_epi16(v, zero), put_four<LENGTHS>(_mm_unpacklo_epi16(v, zero), o));
        }
    }
    return o;
}
template <class C> char* put_one(C c, char* o) {
    const auto last = [c](int shift) { return static_cast<char>(0x80 | (c >> shift & 0x3F)); };
    if (c < 0x80) *o++ = static_cast<char>(c);
    else if (sizeof(C) == 1 || c < 0x800) { *o++ = static_cast<char>(0xC0 | c >> 6); *o++ = last(0); }
    else if (sizeof(C) == 2 || c < 0x10000) { *o++ = static_cast<char>(0xE0 | c >> 12); *o++ = last(6); *o++ = last(0); }
    else { *o++ = static_cast<char>(0xF0 | static_cast<uint32_t>(c) >> 18); *o++ = last(12); *o++ = last(6); *o++ = last(0); }
    return o;
}

template <class C> void write(const C* s, const C* const end, char* o) {
    // Sixteen characters are left for the loop below: room for what put() stores
    // after the end of its own.
    for (; end - s >= 48; s += 32) {
        const __m128i bits = any_bits(s);
        if (ascii<C>(bits)) { copy_ascii(s, o); o += 32; continue; }
        if constexpr (sizeof(C) == 4) {
            if (_mm_movemask_epi8(_mm_cmpgt_epi32(bits, _mm_set1_epi32(0xFFFF)))) { o = put_block<UP_TO_FOUR>(s, o); continue; }
        }
        if (sizeof(C) == 1 || _mm_movemask_epi8(without(bits, 0xF800)) == 0xFFFF) {
            for (int i = 0; i < 32; i += 8) o = put_eight(eight(s + i), o);
            continue;
        }
        __m128i two_bytes = _mm_setzero_si128();
        for (int i = 0; i < 32; i += 8) {
            const __m128i v = eight(s + i);
            two_bytes = _mm_or_si128(two_bytes, _mm_andnot_si128(without(v, 0xFF80), without(v, 0xF800)));
        }
        o = _mm_movemask_epi8(two_bytes) ? put_block<UP_TO_THREE>(s, o) : put_block<ONE_OR_THREE>(s, o);
    }
    while (s != end) o = put_one(*s++, o);
}

template <class C> PyObject* encode(PyObject* text, const C* s) {
    const C* const end = s + PyUnicode_GET_LENGTH(text);
    const Py_ssize_t extra = extra_bytes(s, end);
    if (extra < 0) return PyUnicode_AsUTF8String(text);  // for its UnicodeEncodeError
    PyObject* const bytes = PyBytes_FromStringAndSize(nullptr, end - s + extra);
    if (bytes) write(s, end, PyBytes_AS_STRING(bytes));
    return bytes;
}
}  // namespace probe::utf8::detail
#pragma GCC pop_options
#endif

namespace probe::utf8 {
// text.encode(), of a str.
inline PyObject* encode(PyObject* text) {
#if defined(__x86_64__)
    // Python copies ASCII, and the UTF-8 that a str keeps once C code has asked for
    // it, and is as fast with a short text. What is no str it refuses.
    if (PyUnicode_Check(text) && PyUnicode_GET_LENGTH(text) >= 64 && !PyUnicode_IS_ASCII(text)
        && !reinterpret_cast<PyCompactUnicodeObject*>(text)->utf8 && __builtin_cpu_supports("ssse3")) {
        switch (PyUnicode_KIND(text)) {
            case PyUnicode_1BYTE_KIND: return detail::encode(text, PyUnicode_1BYTE_DATA(text));
            case PyUnicode_2BYTE_KIND: return detail::encode(text, PyUnicode_2BYTE_DATA(text));
            default: return detail::encode(text, PyUnicode_4BYTE_DATA(text));
        }
    }
#endif
    return PyUnicode_AsUTF8String(text);
}
}  // namespace probe::utf8
