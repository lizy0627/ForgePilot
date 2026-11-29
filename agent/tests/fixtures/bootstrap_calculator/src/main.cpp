#include "calculator.hpp"
#include <cstdio>
#include <cstdlib>

int main(int argc, char** argv) {
    if (argc != 3) {
        std::fprintf(stderr, "Usage: calculator <left> <right>\n");
        return 2;
    }
    char* left_end = nullptr;
    char* right_end = nullptr;
    const double left = std::strtod(argv[1], &left_end);
    const double right = std::strtod(argv[2], &right_end);
    if (left_end == argv[1] || *left_end || right_end == argv[2] || *right_end) {
        std::fprintf(stderr, "Both operands must be numbers\n");
        return 2;
    }
    std::printf("%.12g\n", add(left, right));
    return 0;
}
