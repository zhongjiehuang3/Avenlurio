#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

enum { MESSAGE_LIMIT = 64 * 1024 };

static bool read_exactly(int fd, unsigned char *buffer, size_t remaining)
{
    while (remaining > 0) {
        ssize_t count = read(fd, buffer, remaining);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
            return false;
        buffer += count;
        remaining -= (size_t)count;
    }
    return true;
}

static bool write_all(int fd, const unsigned char *buffer, size_t remaining)
{
    while (remaining > 0) {
        ssize_t count = write(fd, buffer, remaining);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
            return false;
        buffer += count;
        remaining -= (size_t)count;
    }
    return true;
}

static void transfer(int source, int destination)
{
    uint32_t size;
    unsigned char frame[sizeof(size) + MESSAGE_LIMIT];

    /* Chrome native messaging uses a 32-bit length in native byte order. */
    while (read_exactly(source, frame, sizeof(size))) {
        memcpy(&size, frame, sizeof(size));
        if (size == 0 || size > MESSAGE_LIMIT ||
            !read_exactly(source, frame + sizeof(size), size) ||
            !write_all(destination, frame, sizeof(size) + size))
            break;
    }
}

static void *send_to_worker(void *argument)
{
    int connection = *(const int *)argument;
    transfer(STDIN_FILENO, connection);
    shutdown(connection, SHUT_WR);
    return NULL;
}

int main(void)
{
    static int connection;
    struct sockaddr_un address = { .sun_family = AF_UNIX };
    const char *path = getenv("AVENLURIO_CHROME_SOCKET");
    if (!path || !*path || strlen(path) >= sizeof(address.sun_path)) {
        fputs("Invalid Ave worker socket path\n", stderr);
        return EXIT_FAILURE;
    }
    memcpy(address.sun_path, path, strlen(path) + 1);

    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) {
        perror("signal");
        return EXIT_FAILURE;
    }
    connection = socket(AF_UNIX, SOCK_STREAM, 0);
    if (connection < 0 || connect(connection, (struct sockaddr *)&address, sizeof(address)) < 0) {
        perror("Connect to Ave worker");
        return EXIT_FAILURE;
    }

    pthread_t sender;
    int error = pthread_create(&sender, NULL, send_to_worker, &connection);
    if (error != 0) {
        fprintf(stderr, "Start Ave worker relay: %s\n", strerror(error));
        return EXIT_FAILURE;
    }
    /* Chrome can keep stdin open after the worker disconnects. */
    transfer(connection, STDOUT_FILENO);
    return EXIT_SUCCESS;
}
