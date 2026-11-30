//! Report rejected H4 HCI commands without logging packet payloads.

use std::{
    io,
    pin::Pin,
    task::{Context, Poll},
};
use tokio::io::{AsyncRead, ReadBuf};

pub struct HciDiagnostics<R> {
    reader: R,
    header: [u8; 7],
    used: usize,
    remaining: usize,
}

impl<R> HciDiagnostics<R> {
    pub fn new(reader: R) -> Self {
        Self {
            reader,
            header: [0; 7],
            used: 0,
            remaining: 0,
        }
    }

    fn observe(&mut self, bytes: &[u8]) -> impl Iterator<Item = (u16, u8)> {
        bytes.iter().filter_map(|&byte| self.observe_byte(byte))
    }

    fn observe_byte(&mut self, byte: u8) -> Option<(u16, u8)> {
        if self.remaining > 0 {
            self.remaining -= 1;
            return None;
        }

        self.header[self.used] = byte;
        self.used += 1;
        let header_len = match self.header[0] {
            0x02 | 0x05 => 5, // ACL or ISO data
            0x03 => 4,        // Synchronous data
            0x04 => 3,        // HCI event
            _ => 1,           // Let the real transport handle invalid data.
        };
        if self.used < header_len {
            return None;
        }

        let packet_len = match self.header[0] {
            0x02 => usize::from(u16::from_le_bytes([self.header[3], self.header[4]])),
            0x05 => usize::from(u16::from_le_bytes([self.header[3], self.header[4]]) & 0x3fff),
            0x03 => usize::from(self.header[3]),
            0x04 => usize::from(self.header[2]),
            _ => 0,
        };
        let command_result =
            self.header[0] == 0x04 && matches!(self.header[1], 0x0e | 0x0f) && packet_len >= 4;
        let extra = if command_result { 4 } else { 0 };
        if self.used < header_len + extra {
            return None;
        }
        self.used = 0;
        self.remaining = packet_len - extra;
        if !command_result {
            return None;
        }

        let (opcode, status) = if self.header[1] == 0x0e {
            ([self.header[4], self.header[5]], self.header[6])
        } else {
            ([self.header[5], self.header[6]], self.header[3])
        };
        (status != 0).then(|| (u16::from_le_bytes(opcode), status))
    }
}

impl<R: AsyncRead + Unpin> AsyncRead for HciDiagnostics<R> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buffer: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let before = buffer.filled().len();
        let result = Pin::new(&mut self.reader).poll_read(cx, buffer);
        if let Poll::Ready(Ok(())) = result {
            for (opcode, status) in self.observe(&buffer.filled()[before..]) {
                eprintln!(
                    "Bluetooth HCI command rejected opcode=0x{opcode:04x} status=0x{status:02x}"
                );
            }
        }
        result
    }
}

#[cfg(test)]
mod tests {
    use super::HciDiagnostics;

    #[test]
    fn diagnoses_only_command_errors_across_reads() {
        let mut observer = HciDiagnostics::new(());
        let bytes = [
            0x02, 0, 0, 7, 0, 0x04, 0x0e, 4, 1, 3, 0x0c, 0x0c, // ACL payload
            0x04, 0x0e, 4, 1, 3, 0x0c, 0, // Successful reset
            0x04, 0x0e, 5, 1, 0x0a, 0x20, 0x0c, 0, // Advertising command rejected
            0x04, 0x0f, 4, 0x0c, 1, 6, 4, // Disconnect command rejected
        ];
        let mut errors = Vec::new();
        for chunk in bytes.chunks(3) {
            errors.extend(observer.observe(chunk));
        }
        assert_eq!(errors, [(0x200a, 0x0c), (0x0406, 0x0c)]);
    }
}
