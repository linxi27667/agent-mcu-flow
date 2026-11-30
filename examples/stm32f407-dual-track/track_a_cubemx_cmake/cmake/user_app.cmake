# 在 CubeMX 生成的根目录 CMakeLists.txt 末尾加 1 行即可零冲突挂入自研业务：
#   include(cmake/user_app.cmake)
file(GLOB_RECURSE USER_APP_SOURCES CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_LIST_DIR}/../driver/*.c"
    "${CMAKE_CURRENT_LIST_DIR}/../application/*.c"
    "${CMAKE_CURRENT_LIST_DIR}/../task/*.c"
    "${CMAKE_CURRENT_LIST_DIR}/../third_party/SEGGER_RTT/*.c"
)
target_sources(${CMAKE_PROJECT_NAME} PRIVATE ${USER_APP_SOURCES})
target_include_directories(${CMAKE_PROJECT_NAME} PRIVATE
    "${CMAKE_CURRENT_LIST_DIR}/../config"
    "${CMAKE_CURRENT_LIST_DIR}/../driver"
    "${CMAKE_CURRENT_LIST_DIR}/../application"
    "${CMAKE_CURRENT_LIST_DIR}/../task"
    "${CMAKE_CURRENT_LIST_DIR}/../third_party/SEGGER_RTT"
)
target_compile_options(${CMAKE_PROJECT_NAME} PRIVATE -Wall -Wextra -Wshadow)
