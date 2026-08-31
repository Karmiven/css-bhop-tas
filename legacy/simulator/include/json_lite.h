#pragma once

#include <cctype>
#include <sstream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

// Минимальный JSON parser/writer для обмена данными между sim_cli и
// optimizer/. Не претендует на полноту RFC 8259 (например, \uXXXX-эскейпы
// в строках не поддерживаются) — только то, что нужно для наших файлов
// ввода-вывода: объекты, массивы, числа, строки, bool, null.
class JsonValue {
public:
    enum class Type { Null, Bool, Number, String, Array, Object };

    Type type = Type::Null;
    bool bool_value = false;
    double number_value = 0.0;
    std::string string_value;
    std::vector<JsonValue> array_value;
    std::vector<std::pair<std::string, JsonValue>> object_value;

    static JsonValue MakeBool(bool b) {
        JsonValue v;
        v.type = Type::Bool;
        v.bool_value = b;
        return v;
    }
    static JsonValue MakeNumber(double n) {
        JsonValue v;
        v.type = Type::Number;
        v.number_value = n;
        return v;
    }
    static JsonValue MakeString(std::string s) {
        JsonValue v;
        v.type = Type::String;
        v.string_value = std::move(s);
        return v;
    }
    static JsonValue MakeArray() {
        JsonValue v;
        v.type = Type::Array;
        return v;
    }
    static JsonValue MakeObject() {
        JsonValue v;
        v.type = Type::Object;
        return v;
    }

    bool Has(const std::string& key) const {
        for (const auto& kv : object_value) {
            if (kv.first == key) return true;
        }
        return false;
    }

    const JsonValue& operator[](const std::string& key) const {
        for (const auto& kv : object_value) {
            if (kv.first == key) return kv.second;
        }
        throw std::runtime_error("JSON: отсутствует поле \"" + key + "\"");
    }

    void Set(const std::string& key, JsonValue value) {
        for (auto& kv : object_value) {
            if (kv.first == key) {
                kv.second = std::move(value);
                return;
            }
        }
        object_value.emplace_back(key, std::move(value));
    }

    void Push(JsonValue value) { array_value.push_back(std::move(value)); }

    double AsNumber() const {
        if (type != Type::Number) throw std::runtime_error("JSON: ожидалось число");
        return number_value;
    }
    bool AsBool() const {
        if (type != Type::Bool) throw std::runtime_error("JSON: ожидался bool");
        return bool_value;
    }
    const std::string& AsString() const {
        if (type != Type::String) throw std::runtime_error("JSON: ожидалась строка");
        return string_value;
    }

    double GetNumber(const std::string& key, double default_value) const {
        return Has(key) ? (*this)[key].AsNumber() : default_value;
    }
    bool GetBool(const std::string& key, bool default_value) const {
        return Has(key) ? (*this)[key].AsBool() : default_value;
    }

    std::string Dump() const {
        std::ostringstream out;
        DumpTo(out);
        return out.str();
    }

private:
    void DumpTo(std::ostringstream& out) const {
        switch (type) {
            case Type::Null:
                out << "null";
                break;
            case Type::Bool:
                out << (bool_value ? "true" : "false");
                break;
            case Type::Number:
                out << number_value;
                break;
            case Type::String: {
                out << '"';
                for (char c : string_value) {
                    if (c == '"' || c == '\\') out << '\\';
                    out << c;
                }
                out << '"';
                break;
            }
            case Type::Array: {
                out << '[';
                for (size_t i = 0; i < array_value.size(); ++i) {
                    if (i) out << ',';
                    array_value[i].DumpTo(out);
                }
                out << ']';
                break;
            }
            case Type::Object: {
                out << '{';
                for (size_t i = 0; i < object_value.size(); ++i) {
                    if (i) out << ',';
                    out << '"' << object_value[i].first << "\":";
                    object_value[i].second.DumpTo(out);
                }
                out << '}';
                break;
            }
        }
    }
};

class JsonParser {
public:
    explicit JsonParser(const std::string& text) : text_(text), pos_(0) {}

    JsonValue Parse() {
        SkipWhitespace();
        JsonValue value = ParseValue();
        return value;
    }

private:
    const std::string& text_;
    size_t pos_;

    void SkipWhitespace() {
        while (pos_ < text_.size() && std::isspace(static_cast<unsigned char>(text_[pos_]))) ++pos_;
    }

    char Peek() const {
        if (pos_ >= text_.size()) throw std::runtime_error("JSON: неожиданный конец файла");
        return text_[pos_];
    }

    char Next() {
        if (pos_ >= text_.size()) throw std::runtime_error("JSON: неожиданный конец файла");
        return text_[pos_++];
    }

    void Expect(char c) {
        if (Peek() != c) throw std::runtime_error(std::string("JSON: ожидался '") + c + "'");
        ++pos_;
    }

    JsonValue ParseValue() {
        SkipWhitespace();
        char c = Peek();
        if (c == '{') return ParseObject();
        if (c == '[') return ParseArray();
        if (c == '"') return JsonValue::MakeString(ParseString());
        if (c == 't' || c == 'f') return ParseBool();
        if (c == 'n') return ParseNull();
        return ParseNumber();
    }

    JsonValue ParseObject() {
        JsonValue obj = JsonValue::MakeObject();
        Expect('{');
        SkipWhitespace();
        if (Peek() == '}') {
            ++pos_;
            return obj;
        }
        while (true) {
            SkipWhitespace();
            std::string key = ParseString();
            SkipWhitespace();
            Expect(':');
            JsonValue value = ParseValue();
            obj.object_value.emplace_back(std::move(key), std::move(value));
            SkipWhitespace();
            char c = Next();
            if (c == '}') break;
            if (c != ',') throw std::runtime_error("JSON: ожидалась ',' или '}'");
        }
        return obj;
    }

    JsonValue ParseArray() {
        JsonValue arr = JsonValue::MakeArray();
        Expect('[');
        SkipWhitespace();
        if (Peek() == ']') {
            ++pos_;
            return arr;
        }
        while (true) {
            arr.array_value.push_back(ParseValue());
            SkipWhitespace();
            char c = Next();
            if (c == ']') break;
            if (c != ',') throw std::runtime_error("JSON: ожидалась ',' или ']'");
        }
        return arr;
    }

    std::string ParseString() {
        Expect('"');
        std::string result;
        while (true) {
            char c = Next();
            if (c == '"') break;
            if (c == '\\') {
                char esc = Next();
                switch (esc) {
                    case '"': result += '"'; break;
                    case '\\': result += '\\'; break;
                    case '/': result += '/'; break;
                    case 'n': result += '\n'; break;
                    case 't': result += '\t'; break;
                    case 'r': result += '\r'; break;
                    default: result += esc; break;
                }
            } else {
                result += c;
            }
        }
        return result;
    }

    JsonValue ParseBool() {
        if (text_.compare(pos_, 4, "true") == 0) {
            pos_ += 4;
            return JsonValue::MakeBool(true);
        }
        if (text_.compare(pos_, 5, "false") == 0) {
            pos_ += 5;
            return JsonValue::MakeBool(false);
        }
        throw std::runtime_error("JSON: некорректный литерал bool");
    }

    JsonValue ParseNull() {
        if (text_.compare(pos_, 4, "null") == 0) {
            pos_ += 4;
            JsonValue v;
            v.type = JsonValue::Type::Null;
            return v;
        }
        throw std::runtime_error("JSON: некорректный литерал null");
    }

    JsonValue ParseNumber() {
        size_t start = pos_;
        if (Peek() == '-') ++pos_;
        while (pos_ < text_.size() &&
               (std::isdigit(static_cast<unsigned char>(text_[pos_])) || text_[pos_] == '.' ||
                text_[pos_] == 'e' || text_[pos_] == 'E' || text_[pos_] == '+' || text_[pos_] == '-')) {
            ++pos_;
        }
        if (pos_ == start) throw std::runtime_error("JSON: ожидалось число");
        return JsonValue::MakeNumber(std::stod(text_.substr(start, pos_ - start)));
    }
};
