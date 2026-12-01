idf_component_register(
    SRCS
        "app_main.c"
        "../application/app_entry.c"
        "../application/safety_fsm.c"
    INCLUDE_DIRS
        "."
        "../config"
        "../application"
)

target_compile_options(${COMPONENT_LIB} PRIVATE
    -Wall
    -Wextra
    -Wshadow
    -Wdouble-promotion
    -fstack-usage
)
