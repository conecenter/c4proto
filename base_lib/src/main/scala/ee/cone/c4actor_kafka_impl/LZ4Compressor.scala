package ee.cone.c4actor_kafka_impl

import com.typesafe.scalalogging.LazyLogging
import ee.cone.c4actor._
import ee.cone.c4di.c4
import net.jpountz.lz4.{LZ4BlockInputStream, LZ4BlockOutputStream}
import okio.{Buffer, BufferedSource, Okio, RealBufferedSource}

@c4("LZ4DeCompressorApp") final 
case class LZ4DeCompressor() extends DeCompressor with LazyLogging {
  def name: String = "lz4"
  def deCompress(compressed: BufferedSource): BufferedSource =
    new RealBufferedSource(Okio.source(new LZ4BlockInputStream(compressed.inputStream())))
}

@c4("LZ4RawCompressorApp") final 
case class LZ4RawCompressor() extends RawCompressor {
  def name: String = "lz4"
  private val minBlockSize = 64 // the smallest block LZ4BlockOutputStream accepts
  private val maxBlockSize = 32000000 // the former fixed block, under the library limit of 1 << 25
  def compress(data: Array[Byte]): Array[Byte] = {
    // the stream allocates two block-sized buffers per call, so a fixed 32 MB block costs 64 MB even for a small body
    val blockSize = Math.max(minBlockSize, Math.min(data.length, maxBlockSize))
    FinallyClose(new Buffer) { buffer =>
      FinallyClose(new LZ4BlockOutputStream(buffer.outputStream(), blockSize)) { lz41 =>
        lz41.write(data)
      }
      buffer.readByteArray()
    }
  }
}
