package ee.cone.c4assemble;

import scala.Product;

public class HashCodeCache {
    private final Product[] cacheItems;
    private final int[] cacheHashes;
    private final int size;
    public HashCodeCache(int size){
        this(new Product[size], new int[size], size);
    }
    // uses the first `size` slots of arrays that may be longer and kept between caches
    public HashCodeCache(Product[] cacheItems, int[] cacheHashes, int size){
        if(size < 0 || size > cacheItems.length || size > cacheHashes.length)
            throw new IllegalArgumentException("cache size " + size + " does not fit its arrays");
        this.cacheItems = cacheItems;
        this.cacheHashes = cacheHashes;
        this.size = size;
    }
    public int get(Product item){
        if(size == 0) return item.hashCode();
        final int pos = Math.floorMod(System.identityHashCode(item), size);
        if(cacheItems[pos] == item) return cacheHashes[pos];
        int hash = item.hashCode();
        cacheItems[pos] = item;
        cacheHashes[pos] = hash;
        return hash;
    }
}
