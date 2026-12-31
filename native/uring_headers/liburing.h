/* The io_uring build's liburing: the system's, with three of the functions that
   Asio calls replaced.

   Asio receives and sends on a socket with recvmsg and sendmsg, for which the
   kernel copies in and checks a msghdr and its iovec each time. With a single
   buffer and neither an address nor control data, recv and send do the same
   for less. They do not fill in msg_flags, which only Asio's async_receive()
   with out_flags reads: the runtime does not use it. */
#pragma once
#include_next <liburing.h>
#include <errno.h>

/* Whether the kernel took the ring's flags (Linux 5.19). An older one goes on
   with recvmsg and sendmsg, to be on the safe side: on a machine with 5.15 recv
   and send made most cases a little faster, but one, a shard thread with 64
   connections, slower (by 4 % and, within the error, by 2 %). Set as the
   runtime is made, before its threads. */
inline bool oldman_ring_cooperates = false;

static inline bool oldman_is_plain(const struct msghdr* msg) {
    return oldman_ring_cooperates && msg->msg_iovlen == 1 && !msg->msg_name && !msg->msg_control;
}
static inline void oldman_prep_recvmsg(struct io_uring_sqe* sqe, int fd, struct msghdr* msg, unsigned flags) {
    if (oldman_is_plain(msg))
        io_uring_prep_recv(sqe, fd, msg->msg_iov->iov_base, msg->msg_iov->iov_len, (int)flags);
    else
        io_uring_prep_recvmsg(sqe, fd, msg, flags);
}
static inline void oldman_prep_sendmsg(struct io_uring_sqe* sqe, int fd, const struct msghdr* msg, unsigned flags) {
    if (oldman_is_plain(msg))
        io_uring_prep_send(sqe, fd, msg->msg_iov->iov_base, msg->msg_iov->iov_len, (int)flags);
    else
        io_uring_prep_sendmsg(sqe, fd, msg, flags);
}
/* The kernel runs a finished operation's remaining work when the ring's thread
   next enters it (Linux 5.19), instead of interrupting that thread for it. */
static inline int oldman_queue_init_params(unsigned entries, struct io_uring* ring, struct io_uring_params* params) {
    const struct io_uring_params asked = *params;
    params->flags |= IORING_SETUP_COOP_TASKRUN | IORING_SETUP_TASKRUN_FLAG;
    int result = io_uring_queue_init_params(entries, ring, params);
    oldman_ring_cooperates = result == 0;
    if (result == -EINVAL) { /* an older kernel */
        *params = asked;
        result = io_uring_queue_init_params(entries, ring, params);
    }
    return result;
}
#define io_uring_queue_init_params oldman_queue_init_params
#define io_uring_prep_recvmsg oldman_prep_recvmsg
#define io_uring_prep_sendmsg oldman_prep_sendmsg
